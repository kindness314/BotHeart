"""Queue inbound messages in channel order without blocking other channels."""
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from botheart.schemas.message import ChannelType, ChatMessage, Platform, SegmentType, text_segment

log = logging.getLogger(__name__)

_COALESCE_PLATFORMS = frozenset({Platform.QQ, Platform.QQBOT, Platform.WEIXIN})


def _can_coalesce(msg: ChatMessage) -> bool:
    """仅对私聊纯文本非命令消息启用短窗口连发聚合，避免延迟命令、图片或群聊。"""
    if msg.is_self or msg.trigger != 'message':
        return False
    if msg.channel.channel_type != ChannelType.PRIVATE or msg.platform not in _COALESCE_PLATFORMS:
        return False
    raw = (msg.raw_text or '').strip()
    if not raw or raw.startswith('/'):
        return False
    return all(seg.type == SegmentType.TEXT for seg in msg.segments)


def _merge_burst(batch: list[ChatMessage]) -> ChatMessage:
    if len(batch) == 1:
        return batch[0]
    latest = batch[-1]
    merged_text = '\n'.join((m.raw_text or '').strip() for m in batch if (m.raw_text or '').strip())
    return latest.model_copy(update={
        'raw_text': merged_text,
        'segments': [text_segment(merged_text)],
    })


@dataclass
class _ChannelQueue:
    messages: asyncio.Queue[ChatMessage]
    submissions: set[asyncio.Task] = field(default_factory=set)
    worker: asyncio.Task | None = None


class ChannelDispatcher:
    def __init__(
        self,
        handle: Callable[[ChatMessage], Awaitable[None]],
        concurrency: int,
        capacity: int,
        *,
        coalesce_s: float | Callable[[], float] = 0.0,
    ):
        self._handle = handle
        self._capacity = capacity
        self._slots = asyncio.Semaphore(concurrency)
        self._channels: dict[str, _ChannelQueue] = {}
        self._closed = False
        self._coalesce_s = coalesce_s

    def _window_s(self) -> float:
        try:
            val = float(self._coalesce_s() if callable(self._coalesce_s) else self._coalesce_s)
        except Exception:
            return 0.0
        return max(0.0, val)

    async def submit(self, msg: ChatMessage) -> None:
        if self._closed or msg.is_self:
            return
        key = msg.channel.key()
        channel = self._channels.get(key)
        if channel is None:
            channel = _ChannelQueue(asyncio.Queue(maxsize=self._capacity))
            self._channels[key] = channel
        if channel.messages.full():
            submitter = asyncio.current_task()
            assert submitter is not None
            channel.submissions.add(submitter)
            try:
                await channel.messages.put(msg)
            finally:
                channel.submissions.discard(submitter)
                if channel.worker is None and channel.messages.empty() and not channel.submissions:
                    del self._channels[key]
        else:
            channel.messages.put_nowait(msg)
        if channel.worker is None:
            channel.worker = asyncio.create_task(self._run(key, channel))

    async def _run(self, key: str, channel: _ChannelQueue) -> None:
        deferred: ChatMessage | None = None
        try:
            while deferred is not None or not channel.messages.empty():
                if deferred is not None:
                    msg = deferred
                    deferred = None
                else:
                    msg = channel.messages.get_nowait()
                window = self._window_s()
                if window > 0 and _can_coalesce(msg):
                    batch = [msg]
                    hard_deadline = time.monotonic() + min(window * 2.5, 4.0)
                    while len(batch) < 5:
                        remaining = hard_deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        try:
                            nxt = await asyncio.wait_for(channel.messages.get(), timeout=min(window, remaining))
                        except asyncio.TimeoutError:
                            break
                        if _can_coalesce(nxt) and nxt.sender_id == msg.sender_id:
                            batch.append(nxt)
                        else:
                            deferred = nxt
                            break
                    msg = _merge_burst(batch)
                try:
                    async with self._slots:
                        await self._handle(msg)
                except Exception:
                    log.exception('处理会话队列失败: %s', key)
        finally:
            channel.worker = None
            if not channel.submissions:
                del self._channels[key]

    async def stop(self) -> None:
        self._closed = True
        tasks: set[asyncio.Task] = set()
        for channel in self._channels.values():
            tasks.update(channel.submissions)
            if channel.worker is not None:
                tasks.add(channel.worker)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._channels.clear()
