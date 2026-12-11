"""Deliver device-generated usage summaries to the paired QQ private chat."""
import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Annotated, Literal, Self

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator

from botheart.adapters.base import AdapterRegistry
from botheart.config import settings
from botheart.core import clock
from botheart.core.db import DB
from botheart.identity.companion import CompanionDevices
from botheart.schemas.message import ChatChannel, ChannelType, OutgoingMessage, Platform, Segment, extract_text, text_segment
from botheart.usage_requests import DEVICE_REQUESTS, device_request_scope, validate_custom_period


DateString = Annotated[str, Field(pattern=r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$')]
DeliveryOutcome = Literal['sent', 'uncertain', 'offline', 'blocked']
SendReport = Callable[[ChatChannel, list[Segment]], Awaitable[OutgoingMessage | None]]
_MAX_REPORT_BODY = 8192


class UsageRequestPreference(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: StrictBool


class UsageReport(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['daily', 'weekly', 'custom']
    start: DateString
    end: DateString
    summary: str = Field(min_length=1, max_length=1200)
    request_id: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode='after')
    def valid_period(self) -> Self:
        start, end = date.fromisoformat(self.start), date.fromisoformat(self.end)
        if self.kind == 'custom':
            validate_custom_period(start, end)
            valid_period = True
        elif self.kind == 'daily':
            valid_period = start == end
        else:
            valid_period = start.weekday() == 0 and (end - start).days == 6
        if not valid_period or not self.summary.strip() or (self.request_id is not None and self.kind != 'custom'):
            raise ValueError('用机报告周期或摘要无效。')
        return self

    def message(self) -> str:
        title = {'daily': '用机日报', 'weekly': '用机周报', 'custom': '自定义用机总结'}[self.kind]
        period = self.start if self.kind == 'daily' else f'{self.start} 至 {self.end}'
        if self.kind == 'custom' and self.end == clock.now_local().date().isoformat():
            period += '（今天为部分数据）'
        return f'{title} · {period}\n{self.summary.strip()}'


async def parse_usage_report(request: Request) -> UsageReport:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_REPORT_BODY:
            raise HTTPException(413, '用机报告请求过大。')
        body.extend(chunk)
    try:
        return UsageReport.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, '用机报告格式、周期或摘要无效。') from None


class UsageReportDelivery:
    def __init__(self, db: DB, devices: CompanionDevices, adapters: AdapterRegistry | None):
        self.db = db
        self.devices = devices
        self.adapters = adapters
        self._pending: dict[str, asyncio.Future[DeliveryOutcome]] = {}

    async def _authorized_device(self, token: str) -> dict:
        device = await self.devices.authenticate(token)
        if device is None:
            raise HTTPException(401, '设备授权已撤销。')
        return device

    async def list_requests(self, token: str) -> dict:
        async with self.db.transaction():
            device = await self._authorized_device(token)
            scope = device_request_scope(device)
            enabled = bool(await self.db.query_one('SELECT 1 FROM usage_report_request_grants WHERE device_id=?',
                                                   (device['id'],)))
            requests = []
            if enabled and await self._channel_allowed(scope[1]):
                requests = await self.db.query(
                    'SELECT r.id,r.start,r.end' + DEVICE_REQUESTS + ' AND r.status IS NULL ORDER BY r.rowid', scope,
                )
        return {'enabled': enabled, 'requests': requests}

    async def set_requests_enabled(self, token: str, enabled: bool) -> bool:
        async with self.db.transaction():
            device = await self._authorized_device(token)
            if enabled:
                await self.db.execute('INSERT INTO usage_report_request_grants(device_id) VALUES(?) '
                                      'ON CONFLICT(device_id) DO NOTHING', (device['id'],))
            else:
                await self.db.execute('DELETE FROM usage_report_request_grants WHERE device_id=?', (device['id'],))
        return enabled

    async def _channel_allowed(self, channel_key: str) -> bool:
        return (settings.private_policy.strip().lower() != 'none' and await self.db.kv_get(channel_key) == '0')

    async def _update_request_status(self, request_id: str, status: str | None) -> None:
        await self.db.execute('UPDATE usage_report_requests SET status=? WHERE id=?', (status, request_id))

    async def deliver(self, token: str, report: UsageReport) -> DeliveryOutcome:
        claim = None
        outcome: DeliveryOutcome = 'uncertain'
        try:
            async with self.db.transaction():
                device = await self._authorized_device(token)
                channel = ChatChannel(platform=Platform(device['platform']), channel_type=ChannelType.PRIVATE,
                                      channel_id=device['account'])
                channel_key = channel.key()
                request_id = report.request_id
                if request_id is not None:
                    request = await self.db.query_one(
                        'SELECT r.status' + DEVICE_REQUESTS + ' AND r.id=? AND r.start=? AND r.end=?',
                        (*device_request_scope(device), request_id, report.start, report.end),
                    )
                    if request is None:
                        raise HTTPException(404, '未找到当前设备可提交的用机总结请求。')
                    key = 'request:' + request_id
                else:
                    period = f'{report.kind}\0{report.start}\0{report.end}'
                    digest = hashlib.sha256(f'{channel_key}\0{period}'.encode()).hexdigest()
                    key = 'companion:usage-report:' + digest
                if not await self._channel_allowed(channel_key):
                    return 'blocked'
                pending = self._pending.get(key)
                if pending is None:
                    saved = request['status'] if request_id is not None else await self.db.kv_get(key)
                    if saved is not None:
                        return 'sent' if saved == 'sent' else 'uncertain'
                    adapter = self.adapters.get(channel.platform) if self.adapters is not None else None
                    if adapter is None:
                        return 'offline'
                    if (channel.platform == Platform.QQ
                            and getattr(getattr(adapter, 'client', None), 'connected', True) is False):
                        return 'offline'
                    send = getattr(adapter, 'send_proactive', None) if channel.platform == Platform.QQBOT else adapter.send
                    if send is None:
                        return 'offline'
                    # A crash at the send boundary can lose the receipt. Reserve the delivery durably first.
                    if request_id is None:
                        await self.db.kv_set(key, 'uncertain')
                    else:
                        await self._update_request_status(request_id, 'uncertain')
                    claim = self._pending[key] = asyncio.get_running_loop().create_future()
            if pending is not None:
                return await asyncio.shield(pending)

            result = await _send_report(send, channel, report.message())
            if request_id is not None:
                if result == 'sent':
                    await self._update_request_status(request_id, 'sent')
                elif result in ('offline', 'blocked'):
                    await self._update_request_status(request_id, None)
            elif result == 'sent':
                await self.db.kv_set(key, 'sent')
            elif result in ('offline', 'blocked'):
                await self.db.execute('DELETE FROM kv WHERE key=? AND value=?', (key, 'uncertain'))
            outcome = result
            return outcome
        finally:
            if claim is not None:
                del self._pending[key]
                claim.set_result(outcome)


async def _send_report(send: SendReport, channel: ChatChannel, text: str) -> DeliveryOutcome:
    try:
        response = await send(channel, [text_segment(text)])
    except Exception:
        return 'uncertain'
    if response is None:
        return 'uncertain'
    if getattr(response, 'delivery_blocked', False):
        return 'blocked'
    if getattr(response, 'delivery_offline', False):
        return 'offline'
    if (not response.delivery_uncertain and response.channel == channel and response.group_msg_id
            and extract_text(response.segments) == text):
        return 'sent'
    return 'uncertain'
