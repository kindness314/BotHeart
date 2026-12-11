"""Queue QQ requests for the devices authorized when the message arrives."""
import re
import time
from datetime import date, timedelta
from uuid import uuid4

from botheart.config import settings
from botheart.core import clock
from botheart.core.db import DB
from botheart.schemas.message import ChannelType, ChatMessage, Platform


_DATE = r'[0-9]{4}-[0-9]{2}-[0-9]{2}'
_PERIOD = re.compile(
    rf'\s*(?:请\s*)?(?:帮我\s*)?(?P<verb>总结|汇总)?\s*'
    rf'(?:(?:最近\s*(?P<days>[0-9]{{1,8}})\s*天)|(?P<month>上个?月)|'
    rf'从\s*(?P<start>{_DATE})\s*(?:到|至)\s*(?P<end>{_DATE}))'
    rf'\s*(?P<subject>的?\s*(?:用机(?:情况|总结|报告)?|手机使用情况))?\s*[。？?！!]?\s*'
)


def validate_custom_period(start: date, end: date) -> None:
    if not 0 <= (end - start).days < 56 or end > clock.now_local().date():
        raise ValueError('请选择不超过 56 天且不含未来日期的有效用机范围。')


def device_request_scope(device: dict) -> tuple[str, str, str]:
    return device['id'], f"{device['platform']}:private:{device['account']}", device['person_id']


DEVICE_REQUESTS = (
    ' FROM usage_report_requests r JOIN usage_report_request_devices d ON d.request_id=r.id'
    ' JOIN usage_report_request_grants g ON g.device_id=d.device_id'
    ' WHERE d.device_id=? AND r.channel_key=? AND r.person_id=?'
)


async def usage_request_reply(db: DB, msg: ChatMessage | None, person_id: str) -> str | None:
    if msg is None:
        return None
    channel = msg.channel
    if (msg.is_self or msg.trigger != 'message' or msg.platform != channel.platform
            or channel.channel_type != ChannelType.PRIVATE or msg.sender_id != channel.channel_id
            or msg.platform not in {Platform.QQ, Platform.QQBOT}):
        return None
    match = _PERIOD.fullmatch(msg.raw_text)
    if match is None or not (match['verb'] or match['subject']):
        return None

    channel_key = channel.key()
    source = (channel_key, person_id, msg.msg_id or msg.id)
    cutoff = time.time() - settings.companion_device_idle_days * 86400
    async with db.transaction():
        if await db.kv_get(channel_key) != '0' or not await db.query_one(
            'SELECT 1 FROM bindings WHERE platform=? AND external_id=? AND person_id=? AND is_owner=1',
            (msg.platform.value, msg.sender_id, person_id),
        ):
            return None
        existing = await db.query_one(
            'SELECT start, end FROM usage_report_requests WHERE channel_key=? AND person_id=? AND source_id=?', source,
        )
        if existing is not None:
            start, end = existing['start'], existing['end']
        else:
            today = clock.now_local().date()
            try:
                if match['days'] is not None:
                    count = int(match['days'])
                    if not 1 <= count <= 56:
                        raise ValueError
                    first, last = today - timedelta(days=count - 1), today
                elif match['month']:
                    last = today.replace(day=1) - timedelta(days=1)
                    first = last.replace(day=1)
                else:
                    first, last = date.fromisoformat(match['start']), date.fromisoformat(match['end'])
                validate_custom_period(first, last)
            except ValueError:
                return '请选择不超过 56 天且不含未来日期的有效用机范围。'
            request_id = uuid4().hex
            start, end = first.isoformat(), last.isoformat()
            eligible = await db.execute_mod(
                'INSERT INTO usage_report_request_devices(device_id,request_id)'
                ' SELECT d.id, ? FROM companion_devices d JOIN bindings b'
                " ON b.platform='companion' AND b.external_id=d.channel_id AND b.person_id=d.person_id"
                ' JOIN usage_report_request_grants g ON g.device_id=d.id'
                ' WHERE d.platform=? AND d.account=? AND d.person_id=?'
                ' AND d.last_seen_at>?',
                (request_id, msg.platform.value, msg.sender_id, person_id, cutoff),
            )
            if not eligible:
                return '请在配对手机的 BotHeart App 开启 QQ 用机总结请求，再发送一次。'
            await db.execute(
                'INSERT INTO usage_report_requests(id,channel_key,person_id,source_id,start,end) VALUES(?,?,?,?,?,?)',
                (request_id, *source, start, end),
            )
    partial = '（今天为部分数据）' if end == clock.now_local().date().isoformat() else ''
    return f'已受理 {start} 至 {end}{partial} 的用机总结请求。已授权的配对手机联网后会获取请求。'
