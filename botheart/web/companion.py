"""Mobile chat routes with their own device authentication."""
import asyncio
import contextlib
import hashlib
import imaplib
import inspect
import json
import logging
import math
import os
import re
import time
from collections import deque
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import UUID4, BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from PIL import Image, ImageOps

from botheart import mail_alerts
from botheart.config import settings
from botheart.anyrouter_relay import request_anyrouter_recovery
from botheart.core.db import loads_json
from botheart.core.outbound_history import list_recent_safe_plugin_events
from botheart.core.phone_actions import MAX_INSTALLED_APPS, phone_actions
from botheart.douyin_recovery import request_recovery
from botheart.identity.bedtime_presence import (
    DEFAULT_BEDTIME_END_MIN,
    DEFAULT_BEDTIME_START_MIN,
    DEFAULT_SUPPRESS_AFTER_SEC,
    read_bedtime_presence,
    record_bedtime_presence,
)
from botheart.identity.companion import CompanionBusy, CompanionDevices, CompanionReceipt, prune_companion_receipts
from botheart.life import busy_key, store_busy
from botheart.mail163 import MailError
from botheart.plugins.builtin.agenda import change_personal_agenda, read_personal_agenda
from botheart.schemas.message import ChatChannel, ChannelType, Platform, Segment, SegmentType
from botheart.web.usage_reports import UsageReportDelivery, UsageRequestPreference, parse_usage_report
from botheart.ysu import agenda, study
from botheart.ysu.relay import login_remote
from botheart.ysu.study import StudyConflict, StudyTasks

log = logging.getLogger(__name__)


class Pairing(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    label: str | None = Field(default=None, max_length=80)


MAX_ATTACHMENT_BYTES = 12 * 1024 * 1024
_MAX_B64_CHARS = 4 * ((MAX_ATTACHMENT_BYTES + 2) // 3)
# Android org.json.JSONObject 会将 Base64 中的 '/' 转义为 '\/'，放宽原始 JSON 请求体上限以兼容所有合法 12 MiB 附件；
# 解码后的 Base64 长度与二进制字节数仍严格受 _MAX_B64_CHARS 与 MAX_ATTACHMENT_BYTES 约束。
MAX_UPLOAD_BODY = _MAX_B64_CHARS * 2 + 4096
MAX_ATTACHMENT_STORAGE_BYTES = 256 * 1024 * 1024
MAX_CHAT_TEXT_CHARS = 4000
HISTORY_PAGE_SIZE = 50
ATTACHMENT_UPLOAD_LIFETIME = 86400
AttachmentID = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{32}$')]


class AttachmentUpload(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
    mime: str = Field(min_length=1, max_length=127, pattern=r'^[a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+$')
    data: str = Field(min_length=1, max_length=_MAX_B64_CHARS)


from botheart.core.companion_blobs import (
    attachment_blob_dir as _attachment_blob_dir,
    attachment_blob_path as _attachment_blob_path,
    make_thumbnail as _thumbnail,
    read_attachment_blob as _read_attachment_blob,
    sweep_orphan_attachment_blobs,
    unlink_attachment_blobs as _unlink_attachment_blobs,
    write_attachment_blob as _write_attachment_blob,
)


def _attachment_metadata(data: dict[str, str]) -> dict[str, str]:
    item = dict(id=data['companion_attachment_id'], name=data['name'], mime=data['mime'])
    if data.get('thumbnail'):
        item['thumbnail'] = data['thumbnail']
    return item


class ChatInput(BaseModel):
    text: str = Field(default='', max_length=MAX_CHAT_TEXT_CHARS)
    request_id: UUID4 | None = None
    attachments: list[AttachmentID] = Field(default_factory=list, max_length=4)
    screen_context: str = Field(default='', max_length=4000)
    supports_phone_actions: bool = False


class InstalledAppEntry(BaseModel):
    model_config = ConfigDict(extra='ignore')
    package: str = Field(min_length=1, max_length=120)
    label: str = Field(default='', max_length=60)


class DeviceCapabilitiesInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    supports_phone_actions: bool = Field(default=True, strict=True)
    assistant_active: bool = Field(default=False, strict=True)
    ui_protocol: int = Field(default=1, ge=1, le=10)
    voice_metrics: dict[str, int | float] | None = None
    installed_apps: list[InstalledAppEntry] | None = Field(default=None, max_length=MAX_INSTALLED_APPS)


class DeviceActionResultInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ok: bool = Field(strict=True)
    message: str = Field(default='', max_length=400)
    details: dict[str, str | int | float | bool | None] | None = None


class TtsInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: str = Field(min_length=1, max_length=300)


def _max_chat_text_chars() -> int:
    return min(settings.max_message_chars, MAX_CHAT_TEXT_CHARS)


def _chat_identity(device: dict) -> str:
    return hashlib.sha256(f"{device['person_id']}\0{device['channel_id']}".encode()).hexdigest()


def _history_boundary(before: str | None) -> tuple[str, tuple]:
    if before is None:
        return '', ()
    try:
        stamp, _, index = before.partition(':')
        rowid = int(index)
        if not -(2**63) <= rowid < 2**63:
            raise ValueError()
        if stamp == 'null':
            return ' AND ts IS NULL AND rowid<?', (rowid,)
        timestamp = float(stamp)
        if not math.isfinite(timestamp):
            raise ValueError()
        return ' AND ((ts,rowid)<(?,?) OR ts IS NULL)', (timestamp, rowid)
    except ValueError:
        raise HTTPException(422, '聊天历史游标无效。') from None


class StudyAcknowledgement(BaseModel):
    id: UUID4
    status: Literal['started', 'stopped']


class ExamSelection(BaseModel):
    id: str = Field(min_length=1, max_length=64)


class AgendaMetadata(BaseModel):
    category: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
    important: bool | None = Field(default=None, strict=True)
    urgent: bool | None = Field(default=None, strict=True)


class AgendaChange(BaseModel):
    action: Literal['add', 'update', 'cancel', 'complete', 'snooze']
    id: str = Field(pattern=r'^(?:[0-9a-f]{12}|[0-9a-f]{32})$')
    title: str = Field(default='', max_length=200)
    starts_at: str = Field(default='', max_length=40)
    ends_at: str | None = Field(default=None, max_length=40)
    minutes: int | None = Field(default=None, ge=0, le=10080)
    remind_at: str | None = Field(default=None, max_length=40)
    deadline: bool = False
    clear_reminders: bool = Field(default=False, strict=True)
    metadata: AgendaMetadata | None = None


class BusyInterval(BaseModel):
    model_config = ConfigDict(extra='forbid')
    start: int = Field(strict=True, ge=0)
    end: int = Field(strict=True, ge=0)


class BusySnapshot(BaseModel):
    model_config = ConfigDict(extra='forbid')
    intervals: list[BusyInterval] = Field(max_length=200)


class BedtimePresenceReport(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool = Field(default=True, strict=True)
    in_use: bool = Field(strict=True)
    screen_off_since: float | None = Field(default=None, ge=0)
    bedtime_start_min: int = Field(default=DEFAULT_BEDTIME_START_MIN, strict=True, ge=0, le=1439)
    bedtime_end_min: int = Field(default=DEFAULT_BEDTIME_END_MIN, strict=True, ge=0, le=1439)
    suppress_after_sec: int = Field(default=DEFAULT_SUPPRESS_AFTER_SEC, strict=True, ge=60, le=3600)
    manual_sleep: bool = Field(default=False, strict=True)
    manual_wake: bool = Field(default=False, strict=True)


def companion_router(db, orchestrator, scheduler=None) -> APIRouter:
    router = APIRouter(prefix='/companion/v1')
    devices = CompanionDevices(db)
    study_tasks = StudyTasks(db)
    usage_reports = UsageReportDelivery(db, devices, getattr(scheduler, 'adapters', None))
    exam_cache = study.ExamCache()
    pairing_attempts: deque[tuple[float, str, object]] = deque()
    next_receipt_prune = float('-inf')

    async def current_device(request: Request) -> tuple[str, dict]:
        scheme, _, token = request.headers.get('Authorization', '').partition(' ')
        device = await devices.authenticate(token) if scheme == 'Bearer' else None
        if device is None:
            raise HTTPException(401, '设备未配对或授权已撤销。')
        return token, device

    def channel_of(device):
        return ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id=device['channel_id'])

    async def require_authorized(token):
        if await devices.authenticate(token) is None:
            raise HTTPException(401, '设备授权已撤销。')

    async def require_exam_owner(person_id: str) -> str:
        owner_channel = await study_tasks.owner_channel(person_id)
        if owner_channel is None:
            raise HTTPException(403, '只有已配置的燕大查询拥有者可以查看或选择考试。')
        return owner_channel

    async def require_mail_owner(person_id: str) -> None:
        key = os.getenv('BOTHEART_MAIL163_OWNER_CHANNEL', '').strip()
        platform, _, sender = key.partition(':private:')
        if platform not in {'qq', 'qqbot'} or not sender or not await db.query_one(
            'SELECT 1 FROM bindings WHERE platform=? AND external_id=? AND person_id=? AND is_owner=1',
            (platform, sender, person_id),
        ):
            raise HTTPException(403, '只有 163 邮箱所有者的配对设备可以接收提醒。')

    @router.get('/usage-report-requests')
    async def list_usage_report_requests(response: Response, auth=Depends(current_device)):
        response.headers['Cache-Control'] = 'no-store'
        return await usage_reports.list_requests(auth[0])

    @router.post('/usage-report-requests')
    async def set_usage_report_requests(body: UsageRequestPreference, response: Response, auth=Depends(current_device)):
        response.headers['Cache-Control'] = 'no-store'
        return {'enabled': await usage_reports.set_requests_enabled(auth[0], body.enabled)}

    @router.post('/usage-reports')
    async def submit_usage_report(request: Request, response: Response, auth=Depends(current_device)):
        report = await parse_usage_report(request)
        token, _ = auth
        status = await usage_reports.deliver(token, report)
        if status == 'offline' or (status == 'blocked' and report.kind == 'custom'):
            raise HTTPException(503, '配对 QQ 暂时无法投递，请稍后重试。')
        if status == 'blocked':
            raise HTTPException(403, '配对 QQ 私聊当前不允许接收报告。')
        response.headers['Cache-Control'] = 'no-store'
        return {'status': status}

    @router.get('/mail-alerts')
    async def current_mail_alerts(
        response: Response, auth=Depends(current_device),
        cursor: str | None = Header(default=None, alias='X-BotHeart-Mail-Cursor', max_length=128),
    ):
        token, device = auth
        await require_mail_owner(device['person_id'])
        try:
            result = await asyncio.to_thread(mail_alerts.poll, settings.data_dir, cursor, token)
        except (MailError, OSError, ValueError, imaplib.IMAP4.error):
            raise HTTPException(503, '邮件提醒暂时不可用。', headers={'Cache-Control': 'no-store'}) from None
        await require_authorized(token)
        await require_mail_owner(device['person_id'])
        response.headers['Cache-Control'] = 'no-store'
        return result

    async def lookup_exams(owner_channel: str, *, max_age: float) -> dict[str, study.ExamSlot]:
        try:
            return await exam_cache.get(owner_channel, max_age=max_age)
        except (ValueError, KeyError, TypeError, OSError):
            raise HTTPException(503, '暂时无法读取燕大考试安排，请稍后再试。') from None

    @router.post('/pair')
    async def pair(body: Pairing, request: Request, response: Response):
        import ipaddress as _ipaddress

        now = time.monotonic()
        peer = request.client.host if request.client is not None else ''
        real_ip_raw = (request.headers.get('x-real-ip') or '').strip()[:64]
        origin = peer
        # 仅当直连来自本机反代回环且 X-Real-IP 为合法 IP 地址时按规范化地址（IPv6 按 /64）细分限流桶（绝不用于鉴权）
        if peer in {'127.0.0.1', '::1'} and real_ip_raw:
            try:
                parsed_ip = _ipaddress.ip_address(real_ip_raw.split('%', 1)[0])
                if isinstance(parsed_ip, _ipaddress.IPv6Address):
                    if parsed_ip.ipv4_mapped is not None:
                        origin = f'proxy:{parsed_ip.ipv4_mapped}'
                    else:
                        origin = f'proxy:{_ipaddress.ip_network(f"{parsed_ip}/64", strict=False)}'
                else:
                    origin = f'proxy:{parsed_ip}'
            except ValueError:
                origin = peer
        while pairing_attempts and pairing_attempts[0][0] <= now - 60:
            pairing_attempts.popleft()
        source = [at for at, host, _ in pairing_attempts if host == origin]
        if len(pairing_attempts) >= 30 or len(source) >= 10:
            retry_at = max(pairing_attempts[0][0] if len(pairing_attempts) >= 30 else 0,
                           source[0] if len(source) >= 10 else 0)
            raise HTTPException(429, '配对尝试过于频繁，请稍后再试。',
                                headers={'Retry-After': str(max(1, int(retry_at + 61 - now)))})
        attempt = (now, origin, object())
        pairing_attempts.append(attempt)
        try:
            token = await devices.redeem(body.code.strip(), label=(body.label or '').strip())
        except ValueError as exc:
            raise HTTPException(401, str(exc)) from None
        if attempt in pairing_attempts:
            pairing_attempts.remove(attempt)
        device = await devices.authenticate(token)
        if device is None:
            raise HTTPException(401, '设备授权已撤销。')
        response.headers['Cache-Control'] = 'no-store'
        return {'token': token, 'chat_identity': _chat_identity(device)}

    async def _build_sync_state(device: dict, channel_key: str) -> dict:
        from botheart.memory.experience import redact_secrets

        now = time.time()
        paired_key = f"{device['platform']}:private:{device['account']}"
        channels = list(dict.fromkeys([paired_key, channel_key]))
        emotion_label = ''
        emotion_desc = ''
        emo_engine = getattr(orchestrator, 'emotion', None)
        if emo_engine is not None:
            try:
                if hasattr(emo_engine, '_load'):
                    await emo_engine._load(paired_key)
                state = emo_engine.get_state(paired_key)
                emotion_label = str(getattr(state, 'label', '') or '')
                emotion_desc = str(state.describe()) if hasattr(state, 'describe') else ''
            except Exception:
                log.debug('读取 Companion 同步情绪失败', exc_info=True)
        ph = ','.join('?' for _ in channels)
        qq_row = await db.query_one(
            "SELECT MAX(ts) AS last_ts FROM messages WHERE channel_key=? AND COALESCE(recalled_at,0)=0 AND COALESCE(restored_at,0)=0",
            (paired_key,),
        )
        notice_rows = await db.query(
            f"SELECT origin, content, ts FROM messages WHERE channel_key IN ({ph}) AND role='assistant' "
            "AND COALESCE(recalled_at,0)=0 AND COALESCE(restored_at,0)=0 AND origin IN ('plugin','reminder','proactive') AND ts>=? "
            "ORDER BY ts DESC, rowid DESC LIMIT 8",
            (*channels, now - 24 * 3600),
        )
        origin_labels = {'plugin': '插件', 'reminder': '提醒', 'proactive': '主动联系'}
        notices: list[dict] = []
        for r in notice_rows:
            full_msg = ' '.join(redact_secrets((r.get('content') or '').strip()).split())
            if not full_msg:
                continue
            notices.append({
                'ts': int(float(r.get('ts') or 0) * 1000),
                'source': origin_labels.get(str(r.get('origin') or ''), '插件'),
                'text': full_msg[:120],
                '_stream': 'message',
                '_full': full_msg,
                '_truncated': False,
            })
        safe_events = await list_recent_safe_plugin_events(db, channels, since_ts=now - 24 * 3600, limit=5)
        for ev in safe_events:
            full_ev = ' '.join(str(ev.get('summary') or '').strip().split())
            if full_ev:
                notices.append({
                    'ts': int(float(ev.get('ts') or 0) * 1000),
                    'source': str(ev.get('plugin') or '插件'),
                    'text': full_ev[:120],
                    '_stream': 'event',
                    '_full': full_ev,
                    # safe_plugin_events 上游已按 160 字截断，达到截断边界时无法证明与长消息为同一事件（R4-08）
                    '_truncated': len(full_ev) >= 158,
                })
        notices.sort(key=lambda item: item['ts'], reverse=True)
        # 仅在双方均为未截断的完整归一化文本且跨通路完全相等时去重（R4-08）
        deduped: list[dict] = []
        for item in notices:
            if not item['_truncated'] and any(
                not prev['_truncated']
                and prev['_stream'] != item['_stream']
                and prev['_full'] == item['_full']
                and abs(prev['ts'] - item['ts']) <= 300_000
                for prev in deduped
            ):
                continue
            deduped.append(item)
            if len(deduped) >= 5:
                break
        notices = [{k: v for k, v in item.items() if not k.startswith('_')} for item in deduped]
        paired_last_ts = int(float(qq_row['last_ts']) * 1000) if qq_row and qq_row.get('last_ts') else 0
        last_notice_ts = notices[0]['ts'] if notices else 0
        return {
            'emotion_label': emotion_label,
            'emotion_desc': emotion_desc,
            'paired_qq_last_at': paired_last_ts,
            'last_plugin_notice_at': last_notice_ts,
            'recent_notices': notices,
            'server_ts': int(now * 1000),
        }

    @router.get('/messages')
    async def messages(
        response: Response, auth=Depends(current_device),
        request_id: UUID4 | None = Header(default=None, alias='X-BotHeart-Request-Id'),
        before: str | None = Query(default=None, max_length=64),
    ):
        token, device = auth
        channel_key = channel_of(device).key()
        from botheart.core.chat_attachments import voice_transcription_configured
        from botheart.core.tts import tts_configured

        result = {'supports_attachments': True, 'supports_attachment_storage': True, 'supports_streaming': True,
                  'supports_phone_actions': True,
                  'supports_cloud_tts': tts_configured(),
                  'chat_identity': _chat_identity(device),
                  'max_text_chars': _max_chat_text_chars(),
                  'supports_voice_transcription': voice_transcription_configured()}
        # Read the receipt first so an accepted receipt is followed by a history read after its commit.
        if request_id is not None:
            receipt = CompanionReceipt(db, channel_key, str(request_id))
            saved = await receipt.read()
            status = saved['status'] if saved else 'unknown'
            if saved is None and await receipt.was_saved():
                status = 'accepted'
            result.update(receipt.payload(status))
        where, args = _history_boundary(before)
        rows = await db.query(
            'SELECT rowid,id,role,content,ts,segments_json FROM messages WHERE channel_key=? AND COALESCE(recalled_at,0)=0 '
            f"AND role IN ('user','assistant'){where} ORDER BY ts DESC,rowid DESC LIMIT ?",
            (channel_key, *args, HISTORY_PAGE_SIZE + 1),
        )
        result['next_before'] = None
        if len(rows) > HISTORY_PAGE_SIZE:
            rows.pop()
            last = rows[-1]
            stamp = last['ts'] if last['ts'] is not None else 'null'
            result['next_before'] = f"{stamp}:{last['rowid']}"
        linked = {}
        for row in rows:
            row.pop('rowid')
            segments = loads_json(row.pop('segments_json'), []) or []
            attachments = [data for segment in segments if (data := segment.get('data', {})).get('companion_attachment_id')]
            if attachments:
                linked[row['id']] = attachments
        available = set()
        if linked:
            placeholders = ','.join('?' for _ in linked)
            items = await db.query(
                f'SELECT id,message_id FROM companion_attachments WHERE channel_key=? AND message_id IN ({placeholders})',
                (channel_key, *linked),
            )
            available = {(item['id'], item['message_id']) for item in items}
        await require_authorized(token)
        for row in rows:
            attachments = linked.get(row['id'])
            if not attachments:
                continue
            items = [_attachment_metadata(item) for item in attachments
                     if (item['companion_attachment_id'], row['id']) in available]
            if items:
                row['attachments'] = items
            if len(items) != len(attachments):
                row['attachment_removed'] = True
        response.headers['Cache-Control'] = 'no-store'
        result['messages'] = list(reversed(rows))
        if before is None:
            result['sync_state'] = await _build_sync_state(device, channel_key)
            await require_authorized(token)
        return result

    @router.get('/study')
    async def current_study(response: Response, auth=Depends(current_device)):
        token, device = auth
        person_id = device['person_id']
        owner_channel = await study_tasks.owner_channel(person_id)
        task = await study_tasks.current(person_id, owner_channel) if owner_channel else None
        await require_authorized(token)
        response.headers['Cache-Control'] = 'no-store'
        return {'study': task if task and task['ends_at'] > time.time() * 1000 else None}

    @router.post('/study')
    async def acknowledge_study(body: StudyAcknowledgement, response: Response, auth=Depends(current_device)):
        token, device = auth
        person_id = device['person_id']
        async with db.transaction():
            await require_authorized(token)
            owner_channel = await study_tasks.owner_channel(person_id)
            try:
                task = await study_tasks.acknowledge(person_id, owner_channel, str(body.id), body.status) if owner_channel else None
            except StudyConflict as exc:
                raise HTTPException(409, str(exc)) from None
            if task is None:
                raise HTTPException(404, '找不到当前复习任务，请刷新后再试。')
        response.headers['Cache-Control'] = 'no-store'
        return {'study': task}

    @router.api_route('/ysu/login', methods=['GET', 'POST'])
    async def ysu_login(request: Request, response: Response, auth=Depends(current_device)):
        token, device = auth
        person_id = device['person_id']
        owner_channel = await require_exam_owner(person_id)
        submission = None
        if request.method == 'POST':
            if request.headers.get('content-encoding', 'identity') != 'identity':
                raise HTTPException(400, '验证码请求格式无效。')
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 512:
                    raise HTTPException(413, '验证码请求过大。')
                body.extend(chunk)
            try:
                data = json.loads(body)
                if data in ({'action': 'start'}, {'action': 'refresh'}):
                    submission = data
                else:
                    challenge_id, code = data['id'], data['code']
                    if not (re.fullmatch(r'[a-f0-9]{32}', challenge_id) and re.fullmatch(r'[A-Za-z0-9]{1,12}', code)):
                        raise ValueError()
                    submission = {'id': challenge_id, 'code': code}
            except (ValueError, TypeError, KeyError):
                raise HTTPException(400, '验证码请求格式无效。') from None
            await require_authorized(token)
            if await require_exam_owner(person_id) != owner_channel:
                raise HTTPException(403, '燕大查询拥有者授权已变更。')
        result = await login_remote(settings.ysu_relay_socket, settings.ysu_relay_token, submission)
        await require_authorized(token)
        if await require_exam_owner(person_id) != owner_channel:
            raise HTTPException(403, '燕大查询拥有者授权已变更。')
        if result.get('state') == 'ready':
            from botheart.plugins.builtin import ysu as ysu_plugin
            ysu_plugin.resume_auth()
        response.headers['Cache-Control'] = 'no-store'
        return result

    async def douyin_recovery_view(response: Response, auth, action: str):
        token, device = auth
        owner = f"{device['platform']}:private:{device['account']}"
        no_store = {'Cache-Control': 'no-store'}
        if not settings.douyin_recovery_owner_channel:
            raise HTTPException(404, '抖音恢复未配置。', headers=no_store)
        if owner != settings.douyin_recovery_owner_channel:
            raise HTTPException(403, '只有指定拥有者的配对设备可以恢复抖音登录。', headers=no_store)
        result = await request_recovery(settings.douyin_recovery_socket, settings.douyin_recovery_token,
                                        action, hashlib.sha256(token.encode()).hexdigest())
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        if owner != settings.douyin_recovery_owner_channel:
            raise HTTPException(403, '抖音恢复授权已变更。', headers=no_store)
        response.headers.update(no_store)
        return result

    @router.get('/douyin/recovery')
    async def douyin_recovery_status(response: Response, auth=Depends(current_device)):
        return await douyin_recovery_view(response, auth, 'status')

    @router.post('/douyin/recovery/{action}')
    async def douyin_recovery_action(action: Literal['start', 'poll', 'cancel'], response: Response,
                                     auth=Depends(current_device)):
        return await douyin_recovery_view(response, auth, action)

    async def require_anyrouter_owner(device) -> None:
        no_store = {'Cache-Control': 'no-store'}
        owner = f"{device['platform']}:private:{device['account']}"
        if not settings.anyrouter_owner_channel:
            raise HTTPException(404, 'AnyRouter 恢复未配置。', headers=no_store)
        if owner != settings.anyrouter_owner_channel:
            raise HTTPException(403, '只有指定拥有者的配对设备可以管理 AnyRouter 登录。', headers=no_store)

    @router.get('/anyrouter/recovery')
    async def anyrouter_recovery_status(response: Response, auth=Depends(current_device)):
        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        await require_anyrouter_owner(device)
        result = await request_anyrouter_recovery(
            settings.anyrouter_relay_socket, settings.anyrouter_relay_token, {'op': 'status'},
        )
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        await require_anyrouter_owner(device)
        response.headers.update(no_store)
        return result

    @router.post('/anyrouter/recovery/checkin')
    async def anyrouter_recovery_checkin(response: Response, auth=Depends(current_device)):
        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        await require_anyrouter_owner(device)
        result = await request_anyrouter_recovery(
            settings.anyrouter_relay_socket, settings.anyrouter_relay_token, {'op': 'checkin'},
        )
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        await require_anyrouter_owner(device)
        response.headers.update(no_store)
        return result

    @router.post('/anyrouter/recovery/login')
    async def anyrouter_recovery_login(request: Request, response: Response, auth=Depends(current_device)):
        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        await require_anyrouter_owner(device)
        if request.headers.get('content-encoding', 'identity') != 'identity':
            raise HTTPException(400, '登录请求格式无效。', headers=no_store)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 1024:
                raise HTTPException(413, '登录请求过大。', headers=no_store)
            body.extend(chunk)
        try:
            data = json.loads(body)
            username = data.get('username') if isinstance(data, dict) else None
            password = data.get('password') if isinstance(data, dict) else None
            if (not isinstance(username, str) or not isinstance(password, str)
                    or not username.strip() or len(username) > 128 or not password or len(password) > 256):
                raise ValueError()
        except (ValueError, UnicodeError):
            raise HTTPException(400, '请输入有效的账号和密码。', headers=no_store) from None
        result = await request_anyrouter_recovery(
            settings.anyrouter_relay_socket,
            settings.anyrouter_relay_token,
            {'op': 'login', 'username': username.strip(), 'password': password},
        )
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        await require_anyrouter_owner(device)
        response.headers.update(no_store)
        return result

    async def is_device_owner(device) -> bool:
        row = await db.query_one(
            "SELECT is_owner FROM bindings WHERE platform=? AND external_id=? AND person_id=? LIMIT 1",
            (device['platform'], device['account'], device['person_id']),
        )
        return bool(row and row.get('is_owner'))

    async def require_device_owner(device) -> None:
        no_store = {'Cache-Control': 'no-store'}
        if not await is_device_owner(device):
            raise HTTPException(403, '仅主人配对设备可以访问此扩展功能。', headers=no_store)

    @router.get('/extensions/cards')
    async def companion_list_extension_cards(response: Response, auth=Depends(current_device)):
        from botheart.core.extensions import extensions

        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        owner_ok = await is_device_owner(device)
        cards = []
        for spec in extensions.list_companion_cards():
            if spec.owner_only and not owner_ok:
                continue
            cards.append({
                'id': spec.id,
                'title': spec.title,
                'subtitle': spec.subtitle,
            })
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        response.headers.update(no_store)
        return {'cards': cards}

    @router.get('/extensions/{ext_id}/card')
    async def companion_get_extension_card(ext_id: str, response: Response, auth=Depends(current_device)):
        from botheart.core.extensions import extensions

        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        spec = extensions.get_companion_card(ext_id)
        if spec is None:
            raise HTTPException(404, '未找到对应扩展卡片。', headers=no_store)
        if spec.owner_only:
            await require_device_owner(device)
        result = await spec.get_card_fn(db, device, agenda_channel(device))
        if not isinstance(result, dict):
            raise HTTPException(502, '扩展卡片响应格式无效。', headers=no_store)
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        if spec.owner_only:
            await require_device_owner(device)
        response.headers.update(no_store)
        return result

    @router.post('/extensions/{ext_id}/actions/{action_id}')
    async def companion_run_extension_action(
        ext_id: str, action_id: str, request: Request, response: Response, auth=Depends(current_device)
    ):
        from botheart.core.extensions import extensions

        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        spec = extensions.get_companion_card(ext_id)
        if spec is None:
            raise HTTPException(404, '未找到对应扩展卡片。', headers=no_store)
        if spec.owner_only:
            await require_device_owner(device)
        raw_body = await request.body()
        if raw_body.strip():
            try:
                payload = json.loads(raw_body.decode('utf-8'))
            except Exception:
                raise HTTPException(400, '请求体 JSON 格式无效。', headers=no_store) from None
            if not isinstance(payload, dict):
                raise HTTPException(400, '请求体必须是 JSON 对象。', headers=no_store)
        else:
            payload = {}
        # 下发实际控制前二次复验设备授权与主人绑定，并在 sync_bus 资源锁内串行执行（与 Web 端同构）
        from botheart.core.sync_bus import sync_bus
        res_key = f'extension:{spec.id}:state'
        async with sync_bus.resource_lock(res_key):
            if await devices.authenticate(token) != device:
                raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
            if spec.owner_only:
                await require_device_owner(device)
            result = await spec.run_action_fn(db, device, agenda_channel(device), action_id, payload)
            if not isinstance(result, dict) or 'ok' not in result:
                raise HTTPException(502, '扩展动作响应缺少结果标志。', headers=no_store)
            if await devices.authenticate(token) != device:
                raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
            if spec.owner_only:
                await require_device_owner(device)
            sync_bus.bump(res_key, actor='companion')
        response.headers.update(no_store)
        return {'ok': bool(result['ok']), 'message': str(result.get('message') or '')}


    @router.post('/device-capabilities')
    async def report_device_capabilities(
        body: DeviceCapabilitiesInput, response: Response, auth=Depends(current_device),
    ):
        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        await require_device_owner(device)
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        apps_raw = (
            [{'package': item.package, 'label': item.label} for item in body.installed_apps]
            if body.installed_apps is not None
            else None
        )
        summary = phone_actions.register_capabilities(
            channel_of(device).key(),
            device.get('id', ''),
            supports_phone_actions=body.supports_phone_actions,
            assistant_active=body.assistant_active,
            ui_protocol=body.ui_protocol,
            voice_metrics=body.voice_metrics,
            installed_apps=apps_raw,
        )
        response.headers.update(no_store)
        return summary

    @router.get('/device-actions/pending')
    async def list_pending_device_actions(response: Response, auth=Depends(current_device)):
        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        await require_device_owner(device)
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        response.headers.update(no_store)
        return {'actions': phone_actions.list_pending(channel_of(device).key(), device.get('id', ''))}

    @router.post('/device-actions/{request_id}/result')
    async def submit_device_action_result(
        request_id: AttachmentID, body: DeviceActionResultInput, response: Response, auth=Depends(current_device),
    ):
        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        await require_device_owner(device)
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        accepted, reason = phone_actions.complete_action(
            request_id,
            channel_key=channel_of(device).key(),
            device_id=device.get('id', ''),
            ok=body.ok,
            message=body.message,
            details=body.details,
        )
        if not accepted:
            raise HTTPException(409, reason, headers=no_store)
        response.headers.update(no_store)
        return {'accepted': True}

    @router.post('/phone-task/{task_id}/resume')
    async def resume_phone_task(task_id: AttachmentID, response: Response, auth=Depends(current_device)):
        from botheart.core.phone_task_runner import phone_task_manager

        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        await require_device_owner(device)
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        ok, msg = phone_task_manager.resume_task(
            task_id, channel_key=channel_of(device).key(), device_id=device.get('id', ''),
        )
        if not ok:
            raise HTTPException(409, msg, headers=no_store)
        response.headers.update(no_store)
        return {'ok': True, 'message': msg}

    @router.post('/phone-task/{task_id}/abort')
    async def abort_phone_task(task_id: AttachmentID, response: Response, auth=Depends(current_device)):
        from botheart.core.phone_task_runner import phone_task_manager

        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        await require_device_owner(device)
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        ok, msg = phone_task_manager.abort_task(
            task_id, channel_key=channel_of(device).key(), device_id=device.get('id', ''),
        )
        if not ok:
            raise HTTPException(409, msg, headers=no_store)
        response.headers.update(no_store)
        return {'ok': True, 'message': msg}

    @router.post('/phone-task/{task_id}/save-recipe')
    async def save_phone_task_recipe(task_id: AttachmentID, response: Response, auth=Depends(current_device)):
        from botheart.core.phone_task_runner import phone_task_manager

        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        await require_device_owner(device)
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        ok, msg, recipe = await phone_task_manager.save_completed_recipe(
            task_id, channel_key=channel_of(device).key(), device_id=device.get('id', ''), db=db,
        )
        if not ok:
            raise HTTPException(409, msg, headers=no_store)
        response.headers.update(no_store)
        return {'ok': True, 'message': msg, 'recipe': recipe}

    @router.post('/tts')
    async def synthesize_companion_tts(body: TtsInput, response: Response, auth=Depends(current_device)):
        from botheart.core.tts import TtsRateLimited, synthesize_speech

        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        await require_device_owner(device)
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        try:
            audio_bytes, mime = await synthesize_speech(body.text, device_id=device.get('id', ''))
        except ValueError as exc:
            raise HTTPException(422, str(exc), headers=no_store) from None
        except TtsRateLimited as exc:
            raise HTTPException(429, str(exc), headers=no_store) from None
        except Exception as exc:
            log.warning('Companion TTS synthesis failed: %s', exc)
            raise HTTPException(503, '云端语音合成暂时不可用。', headers=no_store) from None
        await require_device_owner(device)
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)
        response.headers.update(no_store)
        return {'mime': mime, 'data': b64encode(audio_bytes).decode('ascii')}

    @router.post('/tts/stream')
    async def stream_companion_tts(body: TtsInput, auth=Depends(current_device)):
        from botheart.core.tts import TtsRateLimited, synthesize_speech_stream

        token, device = auth
        no_store = {'Cache-Control': 'no-store'}
        await require_device_owner(device)
        if await devices.authenticate(token) != device:
            raise HTTPException(401, '设备授权已撤销或变更。', headers=no_store)

        gen = synthesize_speech_stream(body.text, device_id=device.get('id', ''))
        try:
            first_chunk, mime = await anext(gen)
        except StopAsyncIteration:
            raise HTTPException(503, '云端语音合成未返回音频数据。', headers=no_store) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc), headers=no_store) from None
        except TtsRateLimited as exc:
            raise HTTPException(429, str(exc), headers=no_store) from None
        except Exception as exc:
            log.warning('Companion streaming TTS failed: %s', exc)
            raise HTTPException(503, '云端语音合成暂时不可用。', headers=no_store) from None

        async def audio_iter():
            try:
                yield first_chunk
                async for chunk, _ in gen:
                    yield chunk
            finally:
                await gen.aclose()

        return StreamingResponse(audio_iter(), media_type=mime, headers=no_store)

    def agenda_channel(device) -> str:
        return ChatChannel(platform=Platform(device['platform']), channel_type=ChannelType.PRIVATE,
                           channel_id=device['account']).key()

    @router.post('/calendar-busy')
    async def import_busy(body: BusySnapshot, response: Response, auth=Depends(current_device)):
        token, device = auth
        try:
            async with db.transaction():
                await require_authorized(token)
                count = await store_busy(db, agenda_channel(device), hashlib.sha256(token.encode()).hexdigest(),
                    [(row.start, row.end) for row in body.intervals], int(time.time()))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        response.headers['Cache-Control'] = 'no-store'
        return {'count': count}

    @router.delete('/calendar-busy', status_code=204)
    async def clear_busy(auth=Depends(current_device)):
        token, device = auth
        async with db.transaction():
            await require_authorized(token)
            await db.execute('DELETE FROM kv WHERE key=?', (busy_key(agenda_channel(device)),))
        return Response(status_code=204, headers={'Cache-Control': 'no-store'})

    @router.get('/bedtime-presence')
    async def get_bedtime_presence(response: Response, auth=Depends(current_device)):
        token, device = auth
        async with db.transaction():
            await require_authorized(token)
            state = await read_bedtime_presence(db, agenda_channel(device))
        response.headers['Cache-Control'] = 'no-store'
        return {'state': state}

    @router.post('/bedtime-presence')
    async def report_bedtime_presence(body: BedtimePresenceReport, response: Response, auth=Depends(current_device)):
        token, device = auth
        async with db.transaction():
            await require_authorized(token)
            state = await record_bedtime_presence(
                db,
                agenda_channel(device),
                enabled=body.enabled,
                in_use=body.in_use,
                screen_off_since=body.screen_off_since,
                bedtime_start_min=body.bedtime_start_min,
                bedtime_end_min=body.bedtime_end_min,
                suppress_after_sec=body.suppress_after_sec,
                manual_sleep=body.manual_sleep,
                manual_wake=body.manual_wake,
            )
        response.headers['Cache-Control'] = 'no-store'
        return {'state': state}

    @router.get('/agenda')
    async def list_agenda(response: Response, auth=Depends(current_device)):
        token, device = auth
        channel = agenda_channel(device)
        async with db.transaction():
            personal = await read_personal_agenda(db, channel)
            owner_channel = await study_tasks.owner_channel(device['person_id'])
            campus = await agenda.read(db, owner_channel) if owner_channel is not None else None
            await require_authorized(token)
        response.headers['Cache-Control'] = 'no-store'
        return {'supports_event_metadata': True, 'supports_agenda_patch': True,
                'personal': [event for event in personal['events'].values() if not event.get('cancelled')],
                'campus': ({key: campus[key] for key in ('status', 'updated_at', 'events', 'periods') if key in campus}
                           if campus is not None else None)}


    @router.post('/agenda')
    async def update_agenda(body: AgendaChange, response: Response, auth=Depends(current_device)):
        if scheduler is None:
            raise HTTPException(503, 'Bot 日程服务暂不可用。')
        token, device = auth
        try:
            async with db.transaction():
                await require_authorized(token)
                fields = body.model_fields_set
                event = await change_personal_agenda(
                    db, scheduler, agenda_channel(device), body.action, body.id,
                    body.title if 'title' in fields else None,
                    body.starts_at if 'starts_at' in fields else None,
                    body.minutes, body.ends_at, preserve_end='ends_at' not in fields,
                    preserve_minutes='minutes' not in fields, clear_reminders=body.clear_reminders,
                    remind_at=body.remind_at, deadline=body.deadline,
                    metadata=body.metadata.model_dump() if body.metadata is not None else None,
                )
        except (ValueError, OverflowError) as exc:
            raise HTTPException(422, str(exc)) from None
        response.headers['Cache-Control'] = 'no-store'
        return {'event': event}


    @router.get('/exams')
    async def list_exams(response: Response, auth=Depends(current_device)):
        token, device = auth
        person_id = device['person_id']
        owner_channel = await require_exam_owner(person_id)
        exams = await lookup_exams(owner_channel, max_age=300)
        await require_authorized(token)
        if await require_exam_owner(person_id) != owner_channel:
            raise HTTPException(403, '燕大查询拥有者授权已变更，请刷新后再试。')
        rows = []
        for exam_id, exam in exams.items():
            opening, closing = exam.opens_at(), exam.closes_at()
            rows.append({'id': exam_id, 'subject': exam.subject,
                         'starts_at': int(opening.timestamp() * 1000) if opening is not None else None,
                         'ends_at': int(closing.timestamp() * 1000) if closing is not None else None})
        response.headers['Cache-Control'] = 'no-store'
        return {'exams': rows}

    @router.post('/exams')
    async def select_exam(body: ExamSelection, response: Response, auth=Depends(current_device)):
        token, device = auth
        person_id = device['person_id']
        owner_channel = await require_exam_owner(person_id)
        exams = await lookup_exams(owner_channel, max_age=120)
        async with db.transaction():
            await require_authorized(token)
            if await require_exam_owner(person_id) != owner_channel:
                raise HTTPException(403, '燕大查询拥有者授权已变更，请刷新后再试。')
            exam = exams.get(body.id)
            if exam is None:
                raise HTTPException(404, '找不到这场考试，请刷新考试列表后再试。')
            opening = exam.opens_at()
            if opening is None:
                raise HTTPException(409, '这场考试的开考时间尚未公布。')
            try:
                task = await study_tasks.create(
                    person_id, owner_channel, 'app', f'exam:{body.id}', exam.subject,
                    int(opening.timestamp() * 1000), exclusive=True,
                    companion_channel_id=device['channel_id'],
                    companion_device_id=device['id'],
                )
            except StudyConflict as exc:
                raise HTTPException(409, str(exc)) from None
            if task is None:
                raise HTTPException(403, '燕大查询拥有者授权已变更，请刷新后再试。')
        response.headers['Cache-Control'] = 'no-store'
        return {'study': task}

    async def prune_abandoned_uploads(key: str) -> list[str]:
        cutoff = time.time() - ATTACHMENT_UPLOAD_LIFETIME
        rows = await db.query(
            'SELECT id FROM companion_attachments WHERE channel_key=? AND message_id IS NULL AND created_at<?',
            (key, cutoff),
        )
        stale_ids = [row['id'] for row in rows]
        if stale_ids:
            await db.execute(
                'DELETE FROM companion_attachments WHERE channel_key=? AND message_id IS NULL AND created_at<?',
                (key, cutoff),
            )
        return stale_ids

    async def attachment_storage(key: str) -> dict:
        row = await db.query_one(
            'SELECT COALESCE(SUM(byte_count),0) AS used_bytes, '
            'COALESCE(SUM(CASE WHEN message_id IS NOT NULL THEN byte_count ELSE 0 END),0) AS sent_bytes '
            'FROM companion_attachments WHERE channel_key=?', (key,),
        )
        return {**row, 'limit_bytes': MAX_ATTACHMENT_STORAGE_BYTES}

    @router.get('/attachments/storage')
    async def get_attachment_storage(response: Response, auth=Depends(current_device)):
        token, device = auth
        key = channel_of(device).key()
        async with db.transaction():
            await require_authorized(token)
            stale_ids = await prune_abandoned_uploads(key)
            result = await attachment_storage(key)
        if stale_ids:
            await asyncio.to_thread(_unlink_attachment_blobs, db, stale_ids)
        response.headers['Cache-Control'] = 'no-store'
        return result

    @router.delete('/attachments/storage')
    async def clear_sent_attachments(response: Response, auth=Depends(current_device)):
        token, device = auth
        key = channel_of(device).key()
        async with db.transaction():
            await require_authorized(token)
            stale_ids = await prune_abandoned_uploads(key)
            sent_rows = await db.query(
                'SELECT id FROM companion_attachments WHERE channel_key=? AND message_id IS NOT NULL', (key,),
            )
            sent_ids = [row['id'] for row in sent_rows]
            await db.execute('DELETE FROM companion_attachments WHERE channel_key=? AND message_id IS NOT NULL', (key,))
            result = await attachment_storage(key)
        to_unlink = stale_ids + sent_ids
        if to_unlink:
            await asyncio.to_thread(_unlink_attachment_blobs, db, to_unlink)
        response.headers['Cache-Control'] = 'no-store'
        return result

    upload_sem = asyncio.Semaphore(2)

    @router.post('/attachments')
    async def upload_attachment(request: Request, response: Response, auth=Depends(current_device)):
        token, device = auth
        async with upload_sem:
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > MAX_UPLOAD_BODY:
                    raise HTTPException(413, '附件不得超过 12 MiB。')
                raw.extend(chunk)
            try:
                body = AttachmentUpload.model_validate_json(raw)
                del raw
                data = b64decode(body.data, validate=True)
            except (ValidationError, Base64Error, ValueError):
                raise HTTPException(422, '附件格式无效。') from None
            if not data or len(data) > MAX_ATTACHMENT_BYTES:
                raise HTTPException(413, '附件必须大于 0 且不超过 12 MiB。')
            mime = body.mime.lower()
            if mime.startswith('video/'):
                raise HTTPException(415, '暂不支持发送视频。')
            name = re.split(r'[/\\]', body.name)[-1].strip()
            if name in ('', '.', '..') or re.search(r'[\x00-\x1f\x7f]', name):
                raise HTTPException(422, '附件名称无效。')
            key = channel_of(device).key()
            pre_storage = await attachment_storage(key)
            if pre_storage['used_bytes'] + len(data) > MAX_ATTACHMENT_STORAGE_BYTES:
                # 若暂存满先清理过期未发附件后再判断是否真满，避免无效大文件落盘 I/O 放大
                async with db.transaction():
                    await require_authorized(token)
                    pre_stale = await prune_abandoned_uploads(key)
                    pre_storage = await attachment_storage(key)
                if pre_stale:
                    await asyncio.to_thread(_unlink_attachment_blobs, db, pre_stale)
                if pre_storage['used_bytes'] + len(data) > MAX_ATTACHMENT_STORAGE_BYTES:
                    raise HTTPException(413, '附件存储已满。', headers={'X-BotHeart-Error': 'attachment_storage_full'})
            item = {'id': uuid4().hex, 'name': name, 'mime': mime}
            blob_written = False
            stale_ids: list[str] = []
            from botheart.core.companion_blobs import blob_write_guard
            with blob_write_guard(item['id']):
                try:
                    await asyncio.to_thread(_write_attachment_blob, db, item['id'], data)
                    blob_written = True
                    async with db.transaction():
                        await require_authorized(token)
                        stale_ids = await prune_abandoned_uploads(key)
                        storage = await attachment_storage(key)
                        full = storage['used_bytes'] + len(data) > MAX_ATTACHMENT_STORAGE_BYTES
                        if not full:
                            await db.execute(
                                'INSERT INTO companion_attachments(id,channel_key,name,mime,body,byte_count,created_at) VALUES(?,?,?,?,?,?,?)',
                                (item['id'], key, name, mime, b'', len(data), time.time()),
                            )
                except BaseException:
                    if blob_written:
                        # 提交阶段被取消时事务可能已完成，补偿删文件前必须核实数据库未登记该附件
                        still_committed = True
                        try:
                            row = await asyncio.shield(
                                db.query_one('SELECT 1 FROM companion_attachments WHERE id=?', (item['id'],))
                            )
                            still_committed = row is not None
                        except BaseException:
                            still_committed = True
                        if not still_committed:
                            await asyncio.to_thread(_unlink_attachment_blobs, db, [item['id']])
                    raise
                if stale_ids:
                    await asyncio.to_thread(_unlink_attachment_blobs, db, stale_ids)
                if full:
                    await asyncio.to_thread(_unlink_attachment_blobs, db, [item['id']])
                    raise HTTPException(413, '附件存储已满。', headers={'X-BotHeart-Error': 'attachment_storage_full'})
            response.headers['Cache-Control'] = 'no-store'
            return item

    @router.get('/attachments/{attachment_id}')
    async def download_attachment(attachment_id: AttachmentID, response: Response, auth=Depends(current_device)):
        token, device = auth
        row = await db.query_one(
            'SELECT a.id,a.name,a.mime,a.body FROM companion_attachments a LEFT JOIN messages m '
            'ON a.message_id=m.id AND a.channel_key=m.channel_key WHERE a.channel_key=? AND a.id=? '
            'AND (a.message_id IS NULL OR (m.id IS NOT NULL AND COALESCE(m.recalled_at,0)=0))',
            (channel_of(device).key(), attachment_id),
        )
        await require_authorized(token)
        if row is None:
            raise HTTPException(404, '附件不存在。')
        payload = await asyncio.to_thread(_read_attachment_blob, db, attachment_id, row['body'])
        if payload is None:
            raise HTTPException(404, '附件文件不存在。')
        response.headers['Cache-Control'] = 'no-store'
        return {**{field: row[field] for field in ('id', 'name', 'mime')}, 'data': b64encode(payload).decode('ascii')}

    @router.delete('/attachments/{attachment_id}', status_code=204)
    async def delete_attachment(attachment_id: AttachmentID, auth=Depends(current_device)):
        token, device = auth
        async with db.transaction():
            await require_authorized(token)
            removed = await db.execute_mod(
                'DELETE FROM companion_attachments WHERE channel_key=? AND id=? '
                'AND (message_id IS NOT NULL OR request_id IS NULL)', (channel_of(device).key(), attachment_id),
            )
            if not removed:
                raise HTTPException(404, '附件不存在或仍在发送。')
        await asyncio.to_thread(_unlink_attachment_blobs, db, [attachment_id])
        return Response(status_code=204, headers={'Cache-Control': 'no-store'})

    def _validate_chat_input(body: ChatInput) -> tuple[str, list[str]]:
        text = body.text.strip()
        limit = _max_chat_text_chars()
        if len(body.text) > limit:
            raise HTTPException(422, f'消息不得超过 {limit} 个字符。')
        ids = body.attachments
        if not text and not ids:
            raise HTTPException(422, '请输入私聊正文或添加附件。')
        if ids and (body.request_id is None or len(set(ids)) != len(ids)):
            raise HTTPException(422, '附件消息需要请求编号和不重复的附件。')
        return text, ids

    async def _claim_chat_receipt(
        token: str, channel: ChatChannel, body: ChatInput, text: str, ids: list[str],
    ) -> tuple[CompanionReceipt, dict | None]:
        nonlocal next_receipt_prune
        receipt = CompanionReceipt(db, channel.key(), str(body.request_id))
        fingerprint = json.dumps([text, ids], ensure_ascii=False) if ids else text
        text_hash = hashlib.sha256(fingerprint.encode()).hexdigest()
        now = time.monotonic()
        if now >= next_receipt_prune:
            await prune_companion_receipts(db)
            next_receipt_prune = now + 3600
        async with db.transaction():
            await require_authorized(token)
            claimed = await receipt.claim(text_hash)
            if not claimed:
                previous = await receipt.read()
                if previous['text_hash'] != text_hash:
                    raise HTTPException(409, '此请求编号已用于其他消息。')
                return receipt, receipt.payload(previous['status'])
            if await receipt.was_saved():
                raise HTTPException(409, '此请求编号的历史消息已保存。请刷新确认。')
            for attachment_id in ids:
                changed = await db.execute_mod(
                    'UPDATE companion_attachments SET request_id=?,created_at=? '
                    'WHERE channel_key=? AND id=? AND request_id IS NULL AND message_id IS NULL',
                    (receipt.request_id, time.time(), channel.key(), attachment_id),
                )
                if not changed:
                    raise HTTPException(404, '附件不存在或已发送。', headers={'X-BotHeart-Error': 'attachment_unavailable'})
        return receipt, None

    async def _prepare_chat_attachments(
        channel: ChatChannel, receipt: CompanionReceipt, ids: list[str],
    ) -> list[Segment]:
        if not ids:
            return []
        from botheart.core.chat_attachments import describe_attachment
        from botheart.guardrails import GuardrailBlocked

        sem = asyncio.Semaphore(3)

        async def _prepare_one(attachment_id: str) -> Segment:
            item = await db.query_one(
                'SELECT name,mime,body FROM companion_attachments WHERE channel_key=? AND id=? AND request_id=?',
                (channel.key(), attachment_id, receipt.request_id),
            )
            if item is None:
                raise CompanionBusy('Companion attachment expired before processing')
            payload = await asyncio.to_thread(_read_attachment_blob, db, attachment_id, item['body'])
            if payload is None:
                raise CompanionBusy('Companion attachment blob missing before processing')
            mime, name = item['mime'], item['name']
            async with sem:
                try:
                    context = await describe_attachment(name, mime, payload)
                except GuardrailBlocked:
                    raise
                except ValueError as error:
                    context = f'读取失败：{error}'
            kind = SegmentType.IMAGE if mime.startswith('image/') else (
                SegmentType.VOICE if mime.startswith('audio/') else SegmentType.FILE)
            metadata = {'companion_attachment_id': attachment_id, 'name': name, 'mime': mime,
                        'attachment_context': context}
            if kind == SegmentType.IMAGE:
                metadata['thumbnail'] = await asyncio.to_thread(_thumbnail, payload)
            return Segment(type=kind, data=metadata)

        return list(await asyncio.gather(*(_prepare_one(aid) for aid in ids)))

    async def _settle_failed_receipt(receipt: CompanionReceipt, *, finalize_accepted: bool = False) -> str:
        async with db.transaction():
            saved = await receipt.read()
            status = saved['status'] if saved else 'rejected'
            # Saving the user message, linking attachments and accepting its receipt share one transaction.
            if status == 'pending':
                await db.execute(
                    'UPDATE companion_attachments SET request_id=NULL '
                    'WHERE channel_key=? AND request_id=? AND message_id IS NULL',
                    receipt.key,
                )
                await receipt.record('rejected')
                status = 'rejected'
            elif finalize_accepted and status == 'accepted':
                await receipt.record('completed')
                status = 'completed'
        return status

    async def _settle_cancelled_stream(
        channel: ChatChannel, receipt: CompanionReceipt | None, partial_text: str, *, plugin_derived: bool = False,
    ) -> None:
        if receipt is None:
            return
        from botheart.memory.experience import redact_secrets

        text_clean = partial_text.strip()
        async with db.transaction():
            saved = await receipt.read()
            status = saved['status'] if saved else ''
            if status == 'pending':
                await db.execute(
                    'UPDATE companion_attachments SET request_id=NULL '
                    'WHERE channel_key=? AND request_id=? AND message_id IS NULL',
                    receipt.key,
                )
                await receipt.record('rejected')
            elif status == 'accepted':
                # 同一事务内确认对应用户原文未被撤回或永久遗忘，防止已遗忘会话被取消结算复活（R3-05）
                user_alive = await db.query_one(
                    "SELECT 1 FROM messages WHERE channel_key=? AND role='user' "
                    "AND (platform_msg_id=? OR id=?) "
                    "AND COALESCE(recalled_at,0)=0 AND restored_at=0 LIMIT 1",
                    (channel.key(), receipt.request_id, receipt.request_id),
                )
                existing_reply = await db.query_one(
                    "SELECT 1 FROM messages WHERE channel_key=? AND role='assistant' AND platform_msg_id=? LIMIT 1",
                    (channel.key(), f'reply:{receipt.request_id}'),
                )
                if text_clean and user_alive is not None and existing_reply is None:
                    await db.execute(
                        'INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,platform_msg_id,plugin_derived) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING',
                        (
                            f'partial-{receipt.request_id}',
                            channel.key(),
                            'assistant',
                            redact_secrets(text_clean),
                            'self',
                            'BotHeart',
                            '[]',
                            time.time(),
                            f'reply:{receipt.request_id}',
                            1 if plugin_derived else 0,
                        ),
                    )
                await receipt.record('completed')

    async def _finalize_chat_result(
        device: dict, channel: ChatChannel, receipt: CompanionReceipt,
        reply: str, attachments: list[Segment],
    ) -> dict:
        await receipt.record('completed')
        result = {'reply': reply, **receipt.payload('completed')}
        if attachments:
            result['attachments'] = [_attachment_metadata(item.data) for item in attachments]
        person_id = device['person_id']
        owner_channel = await study_tasks.owner_channel(person_id)
        if owner_channel:
            task = await study_tasks.by_request(person_id, owner_channel, 'app', f'{channel.key()}:{receipt.request_id}')
            if task is not None:
                result['study'] = task
        return result

    @router.post('/chat')
    async def chat(body: ChatInput, response: Response, auth=Depends(current_device)):
        token, device = auth
        text, ids = _validate_chat_input(body)
        response.headers['Cache-Control'] = 'no-store'
        channel = channel_of(device)
        paired_qq = ChatChannel(platform=Platform(device['platform']), channel_type=ChannelType.PRIVATE,
                                channel_id=device['account'])
        sig_params = inspect.signature(orchestrator.handle_companion).parameters
        supports_device_id = 'device_id' in sig_params
        supports_screen_ctx = 'screen_context' in sig_params
        supports_allow_phone = 'allow_phone_actions' in sig_params
        device_id = device.get('id', '')
        if body.supports_phone_actions and device_id and await is_device_owner(device):
            phone_actions.register_capabilities(channel.key(), device_id, supports_phone_actions=True)
        if body.request_id is None:
            try:
                call_kw: dict = {'paired_qq': paired_qq}
                if supports_device_id:
                    call_kw['device_id'] = device_id
                if supports_screen_ctx and body.screen_context:
                    call_kw['screen_context'] = body.screen_context
                if supports_allow_phone:
                    call_kw['allow_phone_actions'] = bool(body.supports_phone_actions)
                reply = await orchestrator.handle_companion(channel, device['person_id'], text, **call_kw)
            except CompanionBusy:
                raise HTTPException(429, '上一条消息仍在处理，请稍后刷新对话。') from None
            await require_authorized(token)
            return {'reply': reply}

        receipt, early_payload = await _claim_chat_receipt(token, channel, body, text, ids)
        if early_payload is not None:
            return early_payload

        # The claim commits before the turn starts. A cancellation or restart must leave it in place.
        try:
            attachments = await _prepare_chat_attachments(channel, receipt, ids)
            await require_authorized(token)
            kwargs = {'receipt': receipt, 'paired_qq': paired_qq}
            if supports_device_id:
                kwargs['device_id'] = device_id
            if supports_screen_ctx and body.screen_context:
                kwargs['screen_context'] = body.screen_context
            if supports_allow_phone:
                kwargs['allow_phone_actions'] = bool(body.supports_phone_actions)
            if attachments:
                kwargs['attachments'] = attachments
            reply = await orchestrator.handle_companion(channel, device['person_id'], text, **kwargs)
        except Exception as error:
            if not isinstance(error, (CompanionBusy, HTTPException)):
                log.exception('Companion chat failed: request_id=%s', receipt.request_id)
            status = await _settle_failed_receipt(receipt)
            await require_authorized(token)
            return receipt.payload(status)
        result = await _finalize_chat_result(device, channel, receipt, reply, attachments)
        await require_authorized(token)
        return result

    @router.post('/chat/stream')
    async def chat_stream(body: ChatInput, auth=Depends(current_device)):
        token, device = auth
        text, ids = _validate_chat_input(body)
        channel = channel_of(device)
        paired_qq = ChatChannel(platform=Platform(device['platform']), channel_type=ChannelType.PRIVATE,
                                channel_id=device['account'])
        receipt: CompanionReceipt | None = None
        early_payload: dict | None = None
        if body.request_id is not None:
            receipt, early_payload = await _claim_chat_receipt(token, channel, body, text, ids)

        def _ndjson(payload: dict) -> str:
            return json.dumps(payload, ensure_ascii=False) + '\n'

        sig_params = inspect.signature(orchestrator.handle_companion).parameters
        supports_on_chunk = 'on_chunk' in sig_params
        supports_device_id = 'device_id' in sig_params
        supports_screen_ctx = 'screen_context' in sig_params
        supports_allow_phone = 'allow_phone_actions' in sig_params
        device_id = device.get('id', '')
        owner_device = await is_device_owner(device) if device_id else False
        if body.supports_phone_actions and device_id and owner_device:
            phone_actions.register_capabilities(channel.key(), device_id, supports_phone_actions=True)

        async def event_stream():
            if early_payload is not None:
                yield _ndjson({'type': 'done', **early_payload})
                return

            queue: asyncio.Queue[dict | None] = asyncio.Queue(maxsize=256)
            partial = {'text': '', 'plugin_derived': False}

            async def _push_device_action(event_payload: dict) -> None:
                await queue.put(event_payload)

            async def _on_chunk(kind: str, content: str) -> None:
                if kind == 'preview':
                    # P1-4：工具执行前及待审核预览保持独立 preview 事件，客户端仅展示文字、不提前送入不可撤回的语音朗读
                    await queue.put({'type': 'preview', 'text': content})
                    return
                if kind == 'commit':
                    partial['text'] = content
                    partial['plugin_derived'] = False
                    return
                if kind == 'commit_tool':
                    partial['text'] = content
                    partial['plugin_derived'] = True
                    return
                if kind == 'delta':
                    partial['text'] += content
                elif kind == 'replace':
                    partial['text'] = content
                await queue.put({'type': kind, 'text': content})

            async def _producer() -> None:
                attachments: list[Segment] = []
                cancelled = False
                sink_ctx = (
                    phone_actions.bind_stream_sink(channel.key(), device_id, _push_device_action)
                    if (device_id and owner_device)
                    else contextlib.nullcontext()
                )
                try:
                    with sink_ctx:
                        if receipt is not None and ids:
                            await queue.put({'type': 'status', 'text': '正在读取附件…'})
                            attachments = await _prepare_chat_attachments(channel, receipt, ids)
                        await require_authorized(token)
                        kwargs: dict = {'paired_qq': paired_qq}
                        if supports_device_id:
                            kwargs['device_id'] = device_id
                        if supports_screen_ctx and body.screen_context:
                            kwargs['screen_context'] = body.screen_context
                        if supports_allow_phone:
                            kwargs['allow_phone_actions'] = bool(body.supports_phone_actions)
                        if receipt is not None:
                            kwargs['receipt'] = receipt
                        if attachments:
                            kwargs['attachments'] = attachments
                        if supports_on_chunk:
                            kwargs['on_chunk'] = _on_chunk
                        reply = await orchestrator.handle_companion(channel, device['person_id'], text, **kwargs)
                        if receipt is not None:
                            result = await _finalize_chat_result(device, channel, receipt, reply, attachments)
                            await require_authorized(token)
                            await queue.put({'type': 'done', **result})
                        else:
                            await require_authorized(token)
                            await queue.put({'type': 'done', 'reply': reply})
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                except HTTPException as exc:
                    if receipt is not None:
                        status = await _settle_failed_receipt(receipt)
                        await queue.put({'type': 'error', 'code': exc.status_code, 'detail': str(exc.detail),
                                         **receipt.payload(status)})
                    else:
                        await queue.put({'type': 'error', 'code': exc.status_code, 'detail': str(exc.detail)})
                except CompanionBusy:
                    if receipt is not None:
                        status = await _settle_failed_receipt(receipt)
                        await queue.put({'type': 'done', **receipt.payload(status)})
                    else:
                        await queue.put({'type': 'error', 'code': 429, 'detail': '上一条消息仍在处理，请稍后刷新对话。'})
                except Exception:
                    log.exception('Companion stream chat failed: request_id=%s',
                                  receipt.request_id if receipt is not None else 'none')
                    if receipt is not None:
                        status = await _settle_failed_receipt(receipt, finalize_accepted=True)
                        payload = {'type': 'done', **receipt.payload(status)}
                        if status == 'completed':
                            payload['error_detail'] = '消息已保存，但回复生成异常中断，请刷新或重试。'
                        await queue.put(payload)
                    else:
                        await queue.put({'type': 'error', 'code': 500, 'detail': '回复生成失败，请稍后重试。'})
                finally:
                    if not cancelled:
                        await queue.put(None)

            task = asyncio.create_task(_producer())
            revoked_midstream = False
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=20.0)
                    except asyncio.TimeoutError:
                        # 长思考/工具调用期间周期发送轻量保活帧，防反代超时断流（R10-07）
                        if await devices.authenticate(token) != device:
                            revoked_midstream = True
                            phone_actions.revoke_device(channel.key(), device_id)
                            yield _ndjson({'type': 'error', 'code': 401, 'detail': '设备授权已撤销。'})
                            break
                        yield _ndjson({'type': 'ping'})
                        continue
                    if item is None:
                        break
                    # 每次吐块前复核设备授权：撤销设备后立刻中断流，防止泄出撤销后的新正文
                    if await devices.authenticate(token) != device:
                        revoked_midstream = True
                        phone_actions.revoke_device(channel.key(), device_id)
                        yield _ndjson({'type': 'error', 'code': 401, 'detail': '设备授权已撤销。'})
                        break
                    yield _ndjson(item)
            finally:
                if not task.done():
                    import anyio

                    task.cancel()
                    while not queue.empty():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            queue.get_nowait()
                    with anyio.CancelScope(shield=True):
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await task
                        if not revoked_midstream:
                            with contextlib.suppress(Exception):
                                await _settle_cancelled_stream(
                                    channel, receipt, partial['text'],
                                    plugin_derived=bool(partial['plugin_derived']),
                                )
                        elif receipt is not None:
                            with contextlib.suppress(Exception):
                                await _settle_failed_receipt(receipt, finalize_accepted=True)

        return StreamingResponse(
            event_stream(),
            media_type='application/x-ndjson',
            headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'},
        )

    @router.delete('/device', status_code=204)
    async def revoke(auth=Depends(current_device)):
        token, device = auth
        phone_actions.revoke_device(channel_of(device).key(), device.get('id', ''))
        await devices.revoke(token)
        return Response(status_code=204, headers={'Cache-Control': 'no-store'})

    return router
