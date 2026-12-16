"""Queue inbound messages in channel order without blocking other channels."""
import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from botheart.config import settings
from botheart.schemas.message import ChannelType, ChatMessage, Platform, SegmentType, text_segment

log = logging.getLogger(__name__)

_COALESCE_PLATFORMS = frozenset({Platform.QQ, Platform.QQBOT, Platform.WEIXIN})
_FORWARD_MARKER = re.compile(r'\A\[[^\n\]]{1,200}的聊天记录\]\r?\n=== 消息 1 ===')


def _can_coalesce(msg: ChatMessage) -> bool:
    """仅对私聊纯文本非命令、非转发、无附件上下文的消息启用短窗口连发聚合。"""
    if msg.is_self or msg.trigger != 'message':
        return False
    if msg.channel.channel_type != ChannelType.PRIVATE or msg.platform not in _COALESCE_PLATFORMS:
        return False
    raw = (msg.raw_text or '').strip()
    if not raw or raw.startswith('/') or _FORWARD_MARKER.search(raw):
        return False
    return all(
        seg.type == SegmentType.TEXT
        and not seg.data.get('attachment_context')
        and not seg.data.get('forwarded_record')
        for seg in msg.segments
    )


def _merge_burst(batch: list[ChatMessage]) -> ChatMessage:
    if len(batch) == 1:
        return batch[0]
    latest = batch[-1]
    merged_text = '\n'.join((m.raw_text or '').strip() for m in batch if (m.raw_text or '').strip())
    limit = max(256, int(getattr(settings, 'max_message_chars', 4000) or 4000))
    if len(merged_text) > limit:
        merged_text = merged_text[:limit]
    return latest.model_copy(update={
        'raw_text': merged_text,
        'segments': [text_segment(merged_text)],
        'burst_messages': list(batch),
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
                    self._channels.pop(key, None)
        else:
            channel.messages.put_nowait(msg)
        if not self._closed and channel.worker is None:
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
                    merged_len = len((msg.raw_text or '').strip())
                    max_chars = max(256, int(getattr(settings, 'max_message_chars', 4000) or 4000))
                    hard_deadline = time.monotonic() + min(window * 2.5, 4.0)
                    while len(batch) < 5:
                        remaining = hard_deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        get_task = asyncio.create_task(channel.messages.get())
                        try:
                            done, _pending = await asyncio.wait({get_task}, timeout=min(window, remaining))
                            if get_task in done:
                                nxt = get_task.result()
                            else:
                                get_task.cancel()
                                await asyncio.gather(get_task, return_exceptions=True)
                                if not get_task.cancelled() and get_task.exception() is None:
                                    # 恰好在取消瞬间取出了一帧：绝不丢弃，留待本轮或下一轮处理
                                    nxt = get_task.result()
                                else:
                                    break
                        except BaseException:
                            if not get_task.done():
                                get_task.cancel()
                                await asyncio.gather(get_task, return_exceptions=True)
                            raise
                        nxt_len = len((nxt.raw_text or '').strip())
                        if (
                            _can_coalesce(nxt)
                            and nxt.sender_id == msg.sender_id
                            and merged_len + 1 + nxt_len <= max_chars
                        ):
                            batch.append(nxt)
                            merged_len += 1 + nxt_len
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
                self._channels.pop(key, None)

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
