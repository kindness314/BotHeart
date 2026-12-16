"""QQ 官方机器人适配器（开放平台）。

入站：C2C 私聊与群 @ 归一化为 ChatMessage 交给编排器（闸门/记忆/人格/审批全部复用
现有链路，适配器不自行放行任何通道）。

出站：显式回复使用原消息的 msg_id，普通发送使用同一通道最近入站消息。被动窗口内
有额度时带 ``msg_id`` 和递增 ``msg_seq`` 发送，否则按主动开关投递。主动发送入口
不使用被动额度。用户在资料卡关闭「主动消息」推送
（``C2C_MSG_REJECT`` / ``GROUP_MSG_REJECT``）后主动消息不发并记日志，kv 持久化开关；
``*_MSG_RECEIVE`` 恢复。kv 值 ``"0"``=允许（与通道闸门同极性），无记录=允许。

平台会把同一 msg_id 重复推送（官方文档明示「确保消息可达」）：重复推送不重置
被动配额计数，否则 ``msg_seq`` 会重复使用而遭平台拒绝。
"""
from __future__ import annotations

import asyncio
import base64
import re
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
from sqlite3 import Error as SQLiteError
from typing import Any

from botheart.adapters.base import Adapter
from botheart.adapters.qqbot.client import QQBotClient, QQBotError
from botheart.adapters.qqbot.gateway import QQBotGateway
from botheart.config import settings
from botheart.core.bus import EVENT_ADAPTER_CONNECTED, EventBus
from botheart.core.chat_attachments import describe_attachment
from botheart.core.db import DB, dumps_json, loads_json
from botheart.logging import get_logger
from botheart.media.images import _attachment_url
from botheart.memory.experience import PLATFORM_ID_MATCH
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    OutgoingMessage,
    Platform,
    PlatformProfile,
    Segment,
    SegmentType,
    extract_text,
    text_segment,
)

log = get_logger(__name__)

# 主动消息开关：kv 值 "0"=允许（与通道闸门同一极性）；REJECT 写 "1"，RECEIVE 恢复 "0"
_PROACTIVE_PREFIX = "qqbot:proactive:"
_PROACTIVE_ALLOWED = "0"
_PROACTIVE_BLOCKED = "1"
_OUTBOUND_REFERENCE_PREFIX = "qqbot:outbound-reference:"

# 入站配额/通道指针跟踪上限（防无界增长）
_MAX_TRACKED_INBOUND = 2048

# PNG/JPEG 魔数嗅探：决定 file_type=1（图片）还是 4（文件）
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_MAX_ATTACHMENT_BYTES = 12 * 1024 * 1024
_FORWARD_HEADER = re.compile(r'\A\[[^\n\]]{1,200}的聊天记录\]\r?\n=== 消息 1 ===')
_FORWARD_ROW = re.compile(r'^=== 消息 (\d{1,5}) ===\s*$')
_FORWARD_MEDIA = re.compile(r'^(\[附件\d+\] 类型:图片 文件名:(.*?)(?: 尺寸:[^ ]+)?(?: 大小:[^ ]+)?) URL:(\S+)\s*$')
_MAX_FORWARDED_IMAGES = 4

# 一条平台消息的发送方式：("passive", msg_id, msg_seq) 或 ("proactive", "", 0)
_ReplyMode = tuple[str, str, int]


@dataclass
class _InboundQuota:
    """一条入站消息的被动回复配额（按 msg_id 跟踪，重复推送不重置）。"""

    sent_at: float
    used: int = 0
    reference_id: str = ""


def _is_png_or_jpeg(data: bytes) -> bool:
    return data.startswith(_PNG_MAGIC) or data.startswith(_JPEG_MAGIC)


class QQBotAdapter(Adapter):
    platform = Platform.QQBOT

    def __init__(self, bus: EventBus, *, db: DB | None = None) -> None:
        super().__init__(bus)
        self.client = self._make_client()
        self.gateway = self._make_gateway()
        self.db = db
        self._db_owned = False
        self._db_lock = asyncio.Lock()
        self._bot_id = ""
        self._bot_name = ""
        self._last_error = ""
        self._quota: dict[tuple[str, str], _InboundQuota] = {}  # (channel_key, msg_id) → 配额
        self._latest_inbound: dict[str, str] = {}  # channel_key → 最近 msg_id
        self._reference_messages: dict[tuple[str, str], str] = {}
        self._seen_inbound: OrderedDict[tuple[str, str], float] = OrderedDict()  # (channel_key, msg_id) → 首次入站时间
        self._reply_target: ContextVar[tuple[asyncio.Task | None, str, str] | None] = ContextVar(
            "qqbot_reply_target", default=None,
        )
        self._lifecycle_lock = asyncio.Lock()  # start/stop/reload 串行化

    # ---------------------------------------------------------------- 装配

    def _make_client(self) -> QQBotClient:
        return QQBotClient(
            app_id=settings.qqbot_app_id,
            app_secret=settings.qqbot_app_secret,
            api_base=settings.qqbot_api_base,
        )

    def _make_gateway(self) -> QQBotGateway:
        return QQBotGateway(
            token_fn=self.client.access_token,
            gateway_url_fn=self.client.gateway_url,
            on_event=self._on_event,
            clear_token_fn=self.client.invalidate_token,
        )

    async def start(self) -> None:
        async with self._lifecycle_lock:
            await self._start_if_ready()

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            await self._stop_runtime()
            db, owned = self.db, self._db_owned
            self.db, self._db_owned = None, False
            if db is not None and owned:
                try:
                    await db.close()
                except Exception:
                    log.debug("关闭 QQ 官方 bot kv 连接异常", exc_info=True)

    async def reload(self) -> None:
        """Drain accepted events before replacing the gateway and HTTP client."""
        async with self._lifecycle_lock:
            old_gateway = self.gateway
            old_account = (self.client.app_id, self.client.api_base)
            await self._stop_runtime(drain_events=True)
            self.client = self._make_client()
            self.gateway = self._make_gateway()
            if old_account == (self.client.app_id, self.client.api_base):
                self.gateway.session_id = old_gateway.session_id
                self.gateway.last_seq = old_gateway.last_seq
            else:
                self._bot_id = ""
                self._bot_name = ""
                self._quota.clear()
                self._latest_inbound.clear()
                self._reference_messages.clear()
                self._seen_inbound.clear()
            self._last_error = ""
            await self._start_if_ready()
            log.info("QQ 官方 bot 已按新配置重建（state=%s）", self.state)

    async def _start_if_ready(self) -> None:
        """已启用且凭据齐全才连网关；否则待命，等面板配置后 reload。"""
        if not settings.qqbot_enabled:
            log.info("QQ 官方 bot 未启用（BOTHEART_QQBOT_ENABLED=false），适配器待命")
            return
        if not (settings.qqbot_app_id and settings.qqbot_app_secret):
            self._last_error = "未配置 AppID/AppSecret"
            log.warning("QQ 官方 bot 已启用但未配置 AppID/AppSecret，等待面板配置后热重载")
            return
        await self.gateway.start()

    async def _stop_runtime(self, *, drain_events: bool = False) -> None:
        try:
            await self.gateway.stop(drain_events=drain_events)
        except Exception:
            log.exception("停止 QQ 官方 bot 网关失败")
        try:
            await self.client.close()
        except Exception:
            log.debug("关闭 QQ 官方 bot HTTP 会话异常", exc_info=True)

    # ---------------------------------------------------------------- 状态

    @property
    def connected(self) -> bool:
        return bool(self.gateway.connected)

    @property
    def state(self) -> str:
        """disabled（未启用）/ connecting / online / fatal（4914/4915 等终态）/ error。"""
        if not settings.qqbot_enabled:
            return "disabled"
        if self.gateway.fatal_reason:
            return "fatal"
        if self.gateway.connected:
            return "online"
        return "error" if self.last_error else "connecting"

    @property
    def last_error(self) -> str:
        if self.gateway.fatal_reason:
            return self.gateway.fatal_reason
        return self._last_error or self.gateway.last_error

    @property
    def bot_id(self) -> str:
        return self._bot_id

    @property
    def bot_name(self) -> str:
        return self._bot_name

    async def get_profile(self) -> PlatformProfile:
        return PlatformProfile(
            platform=Platform.QQBOT,
            bot_id=self._bot_id,
            bot_name=self._bot_name,
            connected=self.gateway.connected,
        )

    # ---------------------------------------------------------------- 入站

    async def _on_event(self, event_type: str, data: dict) -> None:
        if event_type == "READY":
            user = data.get("user") or {}
            self._bot_id = str(user.get("id") or "")
            self._bot_name = str(user.get("username") or "")
            log.info("QQ 官方 bot 就绪: %s (%s)", self._bot_name or "未知", self._bot_id or "未知")
            await self.bus.emit(EVENT_ADAPTER_CONNECTED, {"platform": self.platform.value})
        elif event_type == "RESUMED":
            await self.bus.emit(EVENT_ADAPTER_CONNECTED, {"platform": self.platform.value})
        elif event_type == "C2C_MESSAGE_CREATE":
            await self._on_c2c_message(data)
        elif event_type in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
            await self._on_group_message(event_type, data)
        elif event_type in ("C2C_MSG_REJECT", "C2C_MSG_RECEIVE"):
            await self._on_proactive_switch(ChannelType.PRIVATE, data.get("openid"),
                                            rejected=event_type.endswith("REJECT"))
        elif event_type in ("GROUP_MSG_REJECT", "GROUP_MSG_RECEIVE"):
            await self._on_proactive_switch(ChannelType.GROUP, data.get("group_openid"),
                                            rejected=event_type.endswith("REJECT"))

    async def _on_c2c_message(self, data: dict) -> None:
        author = data.get("author") or {}
        if author.get("bot"):
            return
        openid = str(author.get("user_openid") or author.get("id") or "")
        if not openid or (self._bot_id and openid == self._bot_id):
            return
        channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id=openid)
        await self._dispatch_inbound(
            channel, data,
            sender_id=openid,
            sender_name=str(author.get("username") or openid),
            mentioned=False,
        )

    async def _on_group_message(self, event_type: str, data: dict) -> None:
        author = data.get("author") or {}
        if author.get("bot"):
            return
        group_openid = str(data.get("group_openid") or "")
        member = str(author.get("member_openid") or author.get("id") or "")
        if not group_openid or not member or (self._bot_id and member == self._bot_id):
            return
        channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.GROUP, channel_id=group_openid)
        await self._dispatch_inbound(
            channel, data,
            sender_id=member,
            sender_name=str(author.get("username") or member),
            # 群 @ 是默认触发方式；全量群消息（GROUP_MESSAGE_CREATE，需额外权限）
            # 不算被 @，交给编排器的群策略判断
            mentioned=event_type == "GROUP_AT_MESSAGE_CREATE",
        )

    def _is_duplicate_inbound(self, channel_key: str, msg_id: str, now: float) -> bool:
        """去重平台重复推送的同一入站 msg_id（600s 窗口 + 上限 2048 条）。"""
        if not msg_id:
            return False
        cutoff = now - 600.0
        while self._seen_inbound:
            first_key, first_ts = next(iter(self._seen_inbound.items()))
            if first_ts < cutoff or len(self._seen_inbound) > 2048:
                self._seen_inbound.pop(first_key, None)
            else:
                break
        key = (channel_key, msg_id)
        if key in self._seen_inbound:
            return True
        self._seen_inbound[key] = now
        return False

    async def _dispatch_inbound(self, channel: ChatChannel, data: dict, *,
                                sender_id: str, sender_name: str, mentioned: bool) -> None:
        received_at = data.get("_received_at")
        if received_at is None:
            received_at = self._now()
        timestamp = self._parse_timestamp(data.get("timestamp"), received_at)
        msg_id = str(data.get("id") or "")
        if self._is_duplicate_inbound(channel.key(), msg_id, received_at):
            log.debug("忽略重复入站 QQ 消息: channel=%s msg_id=%s", channel.key(), msg_id)
            return
        reference_id = self._scene_index(data, 'msg_idx')
        if msg_id:
            self._track_inbound(channel.key(), msg_id, min(timestamp, received_at), reference_id)
        segments: list[Segment] = []
        reference = await self._inbound_reference(channel, data)
        if reference is not None:
            segments.append(reference)
        content = str(data.get("content") or "")
        analyze_attachments = mentioned or channel.channel_type == ChannelType.PRIVATE
        forwarded = data.get('message_type') == 102 or bool(_FORWARD_HEADER.match(content))
        nested = []
        if forwarded:
            content, nested = await self._forwarded_record(content, data.get('msg_elements'), analyze=analyze_attachments)
        if content:
            segment = text_segment(content)
            if forwarded:
                segment.data['forwarded_record'] = '1'
            segments.append(segment)
        if msg_id:
            self._remember_reference(channel, reference_id or msg_id, msg_id)
        segments.extend(await self._attachment_segments(data.get("attachments"), analyze=analyze_attachments))
        segments.extend(nested)
        if msg_id and reference_id and segments:
            segments[0].data['qq_message_index'] = reference_id
        msg = ChatMessage(
            platform=Platform.QQBOT,
            channel=channel,
            sender_id=sender_id,
            sender_name=sender_name,
            segments=segments,
            raw_text=extract_text(segments)[: settings.max_message_chars],
            msg_id=msg_id,
            timestamp=timestamp,
            mentioned=mentioned,
        )
        await self._dispatch(msg)

    async def _forwarded_record(self, content: str, elements: Any, *, analyze: bool) -> tuple[str, list[Segment]]:
        """Read a QQ transcript as data, using the same CDN and byte limits as direct attachments."""
        lines = []
        images = []
        if isinstance(elements, list) and elements and not _FORWARD_HEADER.match(content):
            for number, element in enumerate(elements[:50], 1):
                if not isinstance(element, dict):
                    continue
                author = element.get('author')
                speaker = author.get('username') if isinstance(author, dict) else None
                lines.extend((f'=== 消息 {number} ===', f'[发送者] {speaker or "未知"}',
                              str(element.get('content') or '')[:settings.max_message_chars]))
                attachments = element.get('attachments')
                if isinstance(attachments, list):
                    images.extend((number, item) for item in attachments[:8] if isinstance(item, dict)
                                  and str(item.get('content_type', '')).startswith('image/'))
            if len(elements) > 50:
                lines.append('仅展示前 50 条转发消息。')
        else:
            number = 0
            for line in content[:64_000].splitlines():
                row = _FORWARD_ROW.fullmatch(line)
                if row:
                    number = int(row[1])
                image = _FORWARD_MEDIA.fullmatch(line) if number else None
                if image:
                    lines.append(image[1])
                    images.append((number, {'content_type': 'image/unknown', 'filename': image[2], 'url': image[3]}))
                else:
                    lines.append(line)
            if len(content) > 64_000:
                lines.append('转发正文过长，后续内容已截断。')
        if not analyze:
            return '\n'.join(lines), []

        evidence = []
        results = {}
        for number, item in images[:16]:
            raw = item.get('url')
            approved = _attachment_url(f'https:{raw}' if raw.startswith('//') else raw) if isinstance(raw, str) else None
            if approved is None:
                note = '未能读取图片：缺少受信任的 QQ 下载地址。'
            else:
                file_id = approved.query.get('fileid')
                key = (approved.host, approved.path, file_id) if file_id else str(approved)
                note = results.get(key)
                if note is None:
                    if len(results) >= _MAX_FORWARDED_IMAGES:
                        note = '此图片超过本条转发的读取数量。'
                    else:
                        segment, = await self._attachment_segments([item], analyze=True)
                        note = segment.data['attachment_context']
                        if len(note) > 4000:
                            note = note[:4000] + '\n（图片读取结果已截断。）'
                        results[key] = note
            evidence.append(Segment(type=SegmentType.TEXT, data={
                'name': f'转发消息 {number} 的图片', 'attachment_context': note,
            }))
        if len(images) > 16:
            lines.append('其余图片未读取。')
        return '\n'.join(lines), evidence

    @staticmethod
    def _scene_index(data: dict, name: str) -> str:
        scene = data.get("message_scene") or {}
        return next((value.partition("=")[2] for value in scene.get("ext", [])
                     if isinstance(value, str) and value.startswith(f"{name}=")), "")

    def _remember_reference(self, channel: ChatChannel, index: str, message_id: str) -> None:
        if not index:
            return
        key = (channel.key(), index)
        self._reference_messages[key] = message_id
        if len(self._reference_messages) > _MAX_TRACKED_INBOUND:
            self._reference_messages.pop(next(iter(self._reference_messages)))

    @staticmethod
    def _outbound_reference_key(app_id: str, channel: ChatChannel, index: str) -> str:
        return _OUTBOUND_REFERENCE_PREFIX + dumps_json((app_id, channel.key(), index))

    @staticmethod
    def _history_reference(row: dict, index: str, message_id: str) -> dict[str, str]:
        text = row['content'] or ''
        segments = loads_json(row['segments_json'])
        for segment in segments if isinstance(segments, list) else ():
            data = segment.get('data') if isinstance(segment, dict) else None
            if isinstance(data, dict) and data.get('qq_message_index') == index and data.get('qq_platform_msg_id'):
                message_id = data['qq_platform_msg_id']
                text = data.get('text', text)
                break
        return {"id": message_id, "text": text, "sender_id": row['sender_id'] or '',
                "sender_name": row['sender_name'] or ''}

    async def _inbound_reference(self, channel: ChatChannel, data: dict) -> Segment | None:
        # 官方 MsgElement.msg_idx 对应 MessageScene.ext 的 ref_msg_idx；
        # message_type=103 的官方示例也允许只有一个不带索引的正文元素。
        index = self._scene_index(data, "ref_msg_idx")
        if not index:
            return None
        result = {"id": index}
        elements = data.get("msg_elements")
        if not isinstance(elements, list):
            elements = []
        pending = deque(element for element in elements[:64] if isinstance(element, dict))
        match = None
        visited = 0
        while pending and visited < 128:
            element = pending.popleft()
            visited += 1
            if element.get("msg_idx") == index:
                match = element
                break
            children = element.get("msg_elements")
            if isinstance(children, list):
                for child in children[:32]:
                    if isinstance(child, dict) and len(pending) < 128:
                        pending.append(child)
        if match is None and data.get("message_type") == 103 and len(elements) == 1:
            element = elements[0]
            if isinstance(element, dict) and not element.get("msg_idx"):
                match = element
        db = await self._ensure_db()
        message_id = self._reference_messages.get((channel.key(), index))
        if message_id is None:
            message_id = await db.kv_get(self._outbound_reference_key(self.client.app_id, channel, index))
        if message_id:
            platform_match = PLATFORM_ID_MATCH.format(column='platform_msg_id')
            row = await db.query_one(
                f"SELECT content, sender_id, sender_name, segments_json FROM messages "
                f"WHERE channel_key=? AND (platform_msg_id=? OR {platform_match}) "
                "AND COALESCE(recalled_at, 0)=0 AND restored_at=0 ORDER BY ts DESC LIMIT 1",
                (channel.key(), message_id, message_id),
            )
            # An alias can outlive history. Do not recover deleted or history-free bodies from the cache.
            return Segment(type=SegmentType.REPLY, data=(
                self._history_reference(row, index, message_id) if row is not None else {"id": message_id}
            ))
        if not match or not match.get('content'):
            if index and "," not in index:
                platform_clause = f" OR {PLATFORM_ID_MATCH.format(column='platform_msg_id')}"
                q_params: tuple = (channel.key(), index, index, index)
            else:
                platform_clause = ""
                q_params = (channel.key(), index, index)
            row = await db.query_one(
                "SELECT platform_msg_id, content, sender_id, sender_name, segments_json FROM messages "
                f"WHERE channel_key=? AND (platform_msg_id=?{platform_clause} OR EXISTS ("
                "SELECT 1 FROM json_each(CASE WHEN json_valid(segments_json) THEN segments_json ELSE '[]' END) AS segment "
                "WHERE json_extract(CASE WHEN segment.type='object' THEN segment.value END, '$.data.qq_message_index')=?)) "
                "AND COALESCE(recalled_at, 0)=0 AND restored_at=0 ORDER BY ts DESC LIMIT 1",
                q_params,
            )
            if row is not None:
                result.update(self._history_reference(row, index, row['platform_msg_id'] or index))
        if match is not None:
            if isinstance(match.get("content"), str) and match["content"].strip():
                result["text"] = match["content"]
            author = match.get("author") or {}
            sender_id = author.get("member_openid") or author.get("user_openid") or author.get("id")
            if sender_id:
                result["sender_id"] = str(sender_id)
            if author.get("username"):
                result["sender_name"] = str(author["username"])
        return Segment(type=SegmentType.REPLY, data=result)

    async def _attachment_segments(self, attachments: Any, *, analyze: bool) -> list[Segment]:
        if not isinstance(attachments, list):
            return []
        segments = []
        analyzed_count = 0
        for item in attachments[:8]:
            if not isinstance(item, dict):
                continue
            mime = str(item.get("content_type") or "").partition(";")[0].strip().lower()
            raw_url = item.get("url")
            url = raw_url if isinstance(raw_url, str) else ""
            if url.startswith("//"):
                url = f"https:{url}"
            if mime.startswith("video/"):
                approved_vid = _attachment_url(url)
                if approved_vid is not None:
                    segments.append(Segment(type=SegmentType.VIDEO, data={"url": str(approved_vid)}))
                continue
            if mime.startswith("image/"):
                kind = SegmentType.IMAGE
            elif mime.startswith("audio/") or mime == "voice":
                kind = SegmentType.VOICE
                if mime == "voice":
                    mime = "audio/silk"
            elif mime == "file" or mime.startswith(("application/", "text/")):
                kind = SegmentType.FILE
                if mime == "file":
                    mime = "application/octet-stream"
            else:
                continue

            name = str(item.get("filename") or "").strip()[:255] or {
                SegmentType.IMAGE: "图片", SegmentType.VOICE: "语音", SegmentType.FILE: "文件",
            }[kind]
            metadata = {"name": name, "mime": mime}
            approved_url = _attachment_url(url)
            if not analyze or analyzed_count >= 4:
                if kind == SegmentType.IMAGE and approved_url is not None:
                    metadata['url'] = str(approved_url)
                if analyzed_count >= 4:
                    metadata['attachment_context'] = '未能读取附件：单条消息附件数量超出上限。'
                if kind != SegmentType.IMAGE or approved_url is not None:
                    segments.append(Segment(type=kind, data=metadata))
                continue
            analyzed_count += 1
            size = item.get("size")
            size = size if type(size) is int else None
            if kind == SegmentType.IMAGE and approved_url is not None:
                # QQ 收藏审核仍需原始来源与图片元数据。
                metadata.update(url=str(approved_url), content_type=mime)
                if size is not None:
                    metadata["size"] = str(size)

            raw = None
            wav_url = item.get("voice_wav_url") if kind == SegmentType.VOICE else None
            if isinstance(wav_url, str):
                wav = _attachment_url(f"https:{wav_url}" if wav_url.startswith("//") else wav_url)
                if wav is not None:
                    raw = await self.client.download_attachment(wav, _MAX_ATTACHMENT_BYTES)
                    if raw is not None:
                        mime = metadata["mime"] = "audio/wav"
            if raw is None and approved_url is not None and (size is None or 0 < size <= _MAX_ATTACHMENT_BYTES):
                raw = await self.client.download_attachment(approved_url, _MAX_ATTACHMENT_BYTES, size)

            if raw is None:
                if approved_url is None:
                    context = "未能读取附件：缺少受信任的 QQ 下载地址。"
                elif size is not None and not 0 < size <= _MAX_ATTACHMENT_BYTES:
                    context = "未能读取附件：附件大小无效或超过 12 MiB。"
                else:
                    context = "未能读取附件：QQ 下载失败或返回内容无效。"
            else:
                try:
                    context = await describe_attachment(name, mime, raw)
                except GuardrailBlocked:
                    context = "未能读取附件：当前对外 API 已触发费用禁令暂停，暂未解析该附件。"
                except ValueError as exc:
                    context = f"未能读取附件：{exc}"
            metadata["attachment_context"] = context
            segments.append(Segment(type=kind, data=metadata))
        return segments

    @staticmethod
    def _parse_timestamp(value, received_at: float) -> float:
        """RFC3339/ISO8601 → epoch；字段缺失时使用网关收到帧的时间。"""
        if isinstance(value, str) and value.strip():
            try:
                timestamp = datetime.fromisoformat(value.strip())
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                return timestamp.timestamp()
            except (ValueError, OverflowError, OSError):
                pass
        return received_at

    @staticmethod
    def _now() -> float:
        """当前时间（秒）：单点封装，测试可替换以验证被动窗口过期。"""
        return time.time()

    def _track_inbound(self, channel_key: str, msg_id: str, sent_at: float, reference_id: str) -> None:
        key = channel_key, msg_id
        now = self._now()
        window = settings.qqbot_passive_window_s
        if key in self._quota or now - sent_at > window:
            return
        if len(self._quota) >= _MAX_TRACKED_INBOUND:
            for old_key, quota in tuple(self._quota.items()):
                if now - quota.sent_at > window:
                    del self._quota[old_key]
                    if self._latest_inbound.get(old_key[0]) == old_key[1]:
                        del self._latest_inbound[old_key[0]]
        previous = self._quota.get((channel_key, self._latest_inbound.get(channel_key, "")))
        if len(self._quota) >= _MAX_TRACKED_INBOUND:
            # Keep active sequence numbers intact when the tracking table fills up.
            if previous is not None and previous.sent_at <= sent_at:
                self._latest_inbound.pop(channel_key)
            return
        self._quota[key] = _InboundQuota(sent_at=sent_at, reference_id=reference_id)
        if previous is None or previous.sent_at <= sent_at:
            self._latest_inbound[channel_key] = msg_id

    # ---------------------------------------------------------------- 主动开关（kv）

    async def _on_proactive_switch(self, channel_type: ChannelType, target_id, *, rejected: bool) -> None:
        """用户资料卡「主动消息」开关：REJECT 关闭（kv=1），RECEIVE 恢复（kv=0）。"""
        target = str(target_id or "")
        if not target:
            log.warning("QQ 主动消息开关事件缺少目标 id，已忽略")
            return
        value = _PROACTIVE_BLOCKED if rejected else _PROACTIVE_ALLOWED
        channel = ChatChannel(platform=self.platform, channel_type=channel_type, channel_id=target)
        await (await self._ensure_db()).kv_set(f"{_PROACTIVE_PREFIX}{channel.key()}", value)
        log.info("QQ 主动消息开关更新（%s）: %s", "已关闭" if rejected else "已恢复", target)

    async def _proactive_blocked(self, channel: ChatChannel) -> bool:
        """主动消息开关：kv 无记录或 "0" → 允许；其他值（REJECT 写的 "1"）→ 禁止。"""
        db = await self._ensure_db()
        value = await db.kv_get(f"{_PROACTIVE_PREFIX}{channel.key()}")
        if value is None:
            value = await db.kv_get(f"{_PROACTIVE_PREFIX}{channel.channel_id}")
        return value not in (None, _PROACTIVE_ALLOWED)

    async def proactive_allowed(self, channel: ChatChannel) -> bool:
        return not await self._proactive_blocked(channel)

    async def _ensure_db(self) -> DB:
        """懒连接应用数据库（kv 表）：开关状态要跨重启持久化，而构造只拿 bus。"""
        if self.db is None:
            async with self._db_lock:
                if self.db is None:
                    db = DB(settings.data_dir / "botheart.db")
                    await db.init()
                    self.db, self._db_owned = db, True
        return self.db

    # ---------------------------------------------------------------- 出站

    @staticmethod
    def _scope(channel: ChatChannel) -> str:
        return "c2c" if channel.channel_type == ChannelType.PRIVATE else "group"

    def _passive_quota(self, channel: ChatChannel, msg_id: str) -> _InboundQuota | None:
        quota = self._quota.get((channel.key(), msg_id)) if msg_id else None
        limit = (settings.qqbot_passive_max_c2c if channel.channel_type == ChannelType.PRIVATE
                 else settings.qqbot_passive_max_group)
        if quota is not None and quota.used < limit and self._now() - quota.sent_at <= settings.qqbot_passive_window_s:
            return quota
        return None

    async def _next_reply_mode(self, channel: ChatChannel, msg_id: str) -> _ReplyMode | None:
        quota = self._passive_quota(channel, msg_id)
        if quota is not None:
            # Consume the sequence only for a send attempt. A failed POST can still have reached QQ.
            quota.used += 1
            return ("passive", msg_id, quota.used)
        if await self._proactive_blocked(channel):
            return None
        return ("proactive", "", 0)

    @contextmanager
    def replying_to(self, message: ChatMessage):
        """Bind synchronous sends in the current turn to its triggering message."""
        token = self._reply_target.set((asyncio.current_task(), message.channel.key(), message.msg_id))
        try:
            yield
        finally:
            self._reply_target.reset(token)

    def _reply_message_id(self, channel: ChatChannel) -> str:
        target = self._reply_target.get()
        key = channel.key()
        if target is not None and target[0] is asyncio.current_task() and target[1] == key:
            return target[2]
        return self._latest_inbound.get(key, "")

    async def send(self, channel: ChatChannel, segments: list[Segment]) -> OutgoingMessage:
        return await self._emit(channel, self._outbound_parts(segments), proactive_only=False)

    async def send_proactive(self, channel: ChatChannel, segments: list[Segment]) -> OutgoingMessage:
        """Send only a proactive message, subject to the recipient's QQ switch."""
        return await self._emit(channel, self._outbound_parts(segments), proactive_only=True)

    @staticmethod
    def _outbound_parts(segments: list[Segment]) -> list[str | Segment]:
        """文本段合并为一条（超长在发送时按 chunk_limit 切分），图片段保留，先文本后图片。

        引用与艾特段作为元数据保留，分别由被动和主动发送路径编码。
        """
        texts: list[str] = []
        for seg in segments:
            if seg.type == SegmentType.TEXT:
                texts.append(seg.data.get("text", ""))
            elif seg.type not in (SegmentType.IMAGE, SegmentType.REPLY, SegmentType.AT):
                texts.append(extract_text([seg]))
        parts: list[str | Segment] = [seg for seg in segments if seg.type in (SegmentType.AT, SegmentType.REPLY)]
        merged = "".join(texts)
        if merged:
            parts.append(merged)
        parts.extend(seg for seg in segments if seg.type == SegmentType.IMAGE)
        return parts

    async def _emit(self, channel: ChatChannel, parts: list[str | Segment], *,
                    proactive_only: bool) -> OutgoingMessage:
        """Return the confirmed prefix and its platform receipt IDs."""
        gateway = self.gateway
        client = self.client
        outgoing = OutgoingMessage(channel=channel)
        if not gateway.connected:
            log.warning("QQ 官方 bot 未连接，消息未发送（channel=%s）", channel.key())
            outgoing.delivery_offline = True
            return outgoing
        message_ids: list[str] = []
        mention = ""
        if channel.channel_type == ChannelType.GROUP:
            mention = "".join(
                f'<qqbot-at-user id="{escape(seg.data["qq"], quote=True)}" /> '
                for seg in parts if isinstance(seg, Segment)
                and seg.type == SegmentType.AT and seg.data.get("qq")
            )
        reply = next((part for part in parts if isinstance(part, Segment)
                      and part.type == SegmentType.REPLY), None)
        if proactive_only:
            reply_to = ""
        elif reply is not None:
            reply_to = reply.data.get('id', '')
        else:
            reply_to = self._reply_message_id(channel)
        attempted = False
        try:
            for part in parts:
                if isinstance(part, Segment) and part.type in (SegmentType.AT, SegmentType.REPLY):
                    continue
                if isinstance(part, str):
                    limit = max(int(settings.qqbot_text_chunk_limit) - len(mention), 1)
                    chunks: list[str | Segment] = [part[i:i + limit] for i in range(0, len(part), limit)]
                else:
                    chunks = [part]
                for chunk in chunks:
                    if not gateway.connected:
                        outgoing.delivery_offline = not attempted
                        break
                    if isinstance(chunk, Segment):
                        if self._passive_quota(channel, reply_to) is None and await self._proactive_blocked(channel):
                            log.warning("QQ 主动消息开关已关闭，图片未发送（channel=%s）", channel.key())
                            outgoing.delivery_blocked = not attempted
                            break
                        if not gateway.connected:
                            outgoing.delivery_offline = not attempted
                            break
                        body = {"msg_type": 7, "media": {"file_info": await self._upload_image(channel, chunk)}}
                    if not gateway.connected:
                        outgoing.delivery_offline = not attempted
                        break
                    mode = await self._next_reply_mode(channel, reply_to)
                    if mode is None:
                        log.warning("QQ 主动消息开关已关闭，消息未发送（channel=%s）", channel.key())
                        outgoing.delivery_blocked = not attempted
                        break
                    if not gateway.connected:
                        outgoing.delivery_offline = not attempted
                        break
                    reference_id = ""
                    if reply is not None and mode[0] == "passive" and channel.channel_type == ChannelType.GROUP:
                        reference_id = self._quota[(channel.key(), mode[1])].reference_id
                        if not reference_id:
                            log.warning("QQ 原消息未提供 msg_idx，无法展示真实引用（channel=%s）", channel.key())
                    if isinstance(chunk, str):
                        body = {"msg_type": 2, "markdown": {"content": ("" if reference_id else mention) + chunk}}
                    if reference_id:
                        body["message_reference"] = {"message_id": reference_id}
                    attempted = True
                    response = await self._send_body(channel, body, mode)
                    message_id = str(response.get("id") or "")
                    if not message_id:
                        log.error("QQ 官方 bot 发送未返回消息 ID，停止后续发送（channel=%s）", channel.key())
                        outgoing.delivery_uncertain = not message_ids
                        break
                    message_ids.append(message_id)
                    segment = text_segment(chunk) if isinstance(chunk, str) else chunk
                    outgoing.segments.append(segment)
                    if isinstance(chunk, str):
                        ref_idx = str((response.get("ext_info") or {}).get("ref_idx") or message_id)
                        if client is self.client:
                            self._remember_reference(channel, ref_idx, message_id)
                        if ref_idx != message_id:
                            segment.data.update(qq_message_index=ref_idx, qq_platform_msg_id=message_id)
                            try:
                                key = self._outbound_reference_key(client.app_id, channel, ref_idx)
                                await (await self._ensure_db()).kv_set(key, message_id)
                            except (SQLiteError, OSError):
                                log.exception("QQ 已确认发送，保存引用索引失败（channel=%s）", channel.key())
                    mention = ""
                    reply = None
                else:
                    continue
                break
        except QQBotError as exc:
            log.error("QQ 官方 bot 发送失败（channel=%s, status=%s, code=%s）: %s",
                      channel.key(), exc.status, exc.code, exc)
            if attempted and not message_ids and (exc.status == 0 or exc.status >= 500 or
                                                  200 <= exc.status < 300 and exc.code is None):
                outgoing.delivery_uncertain = True
        outgoing.group_msg_id = ",".join(message_ids)
        return outgoing

    async def _send_body(self, channel: ChatChannel, body: dict, mode: _ReplyMode) -> dict:
        """被动回复带 msg_id + msg_seq，主动消息两者都不带。"""
        if mode[0] == "passive":
            body["msg_id"] = mode[1]
            body["msg_seq"] = mode[2]
        return await self.client.send_message(scope=self._scope(channel), target_id=channel.channel_id, body=body)

    async def _upload(self, channel: ChatChannel, *, file_type: int, data: bytes | None = None,
                      url: str | None = None, file_name: str | None = None) -> str:
        """上传富媒体并返回 file_info（二进制直传先做体积自限）。"""
        if data is not None:
            limit = int(settings.qqbot_media_inline_max)
            if len(data) > limit:
                raise QQBotError(f"媒体 {len(data)} 字节超过内联上限 {limit}")
        resp = await self.client.upload_media(
            scope=self._scope(channel), target_id=channel.channel_id,
            file_type=file_type, file_name=file_name, data=data, url=url,
        )
        file_info = str(resp.get("file_info") or "")
        if not file_info:
            raise QQBotError("上传响应缺少 file_info")
        return file_info

    async def _upload_image(self, channel: ChatChannel, seg: Segment) -> str:
        """图片段上传：``base64://`` 前缀（沙箱产物）直传，或 ``url`` 交平台转存。"""
        file_ref = str(seg.data.get("file") or "")
        url = str(seg.data.get("url") or "")
        if file_ref.startswith("base64://"):
            try:
                data = base64.b64decode(file_ref[len("base64://"):])
            except ValueError as exc:
                raise QQBotError(f"图片 base64 解码失败: {exc}") from exc
            return await self._upload(channel, file_type=1, data=data)
        if url:
            return await self._upload(channel, file_type=1, url=url)
        raise QQBotError("图片段缺少 base64:// 或 url")

    async def send_file(self, channel: ChatChannel, name: str, b64: str) -> bool:
        """上传并发送文件（PNG/JPEG → file_type=1，其余 → file_type=4 且带 file_name）。

        未连接 / 解码失败 / 超过 ``qqbot_media_inline_max`` / 主动开关关闭 / 平台拒绝
        一律返回 False（不抛异常、不假报成功），编排器据此只列文件名。
        """
        gateway = self.gateway
        if not gateway.connected:
            log.warning("QQ 官方 bot 未连接，文件丢弃: %s", name)
            return False
        try:
            data = base64.b64decode(b64 or "")
            if len(data) > int(settings.qqbot_media_inline_max):
                log.warning("文件 %s 共 %d 字节，超过内联上限 %d，未发送",
                            name, len(data), int(settings.qqbot_media_inline_max))
                return False
            reply_to = self._reply_message_id(channel)
            if self._passive_quota(channel, reply_to) is None and await self._proactive_blocked(channel):
                log.warning("QQ 主动消息开关已关闭，文件不发送（channel=%s）: %s", channel.key(), name)
                return False
            if not gateway.connected:
                return False
            file_type = 1 if _is_png_or_jpeg(data) else 4
            file_info = await self._upload(
                channel, file_type=file_type, data=data,
                file_name=None if file_type == 1 else name,
            )
            if not gateway.connected:
                return False
            mode = await self._next_reply_mode(channel, reply_to)
            if mode is None or not gateway.connected:
                return False
            response = await self._send_body(channel, {"msg_type": 7, "media": {"file_info": file_info}}, mode)
            message_id = str(response.get("id") or "")
            if not message_id:
                log.error("QQ 官方 bot 文件发送未返回消息 ID: %s", name)
            return bool(message_id)
        except QQBotError as exc:
            log.error("文件发送失败（%s, status=%s, code=%s）: %s", name, exc.status, exc.code, exc)
            return False
        except Exception:
            log.exception("文件发送异常: %s", name)
            return False
