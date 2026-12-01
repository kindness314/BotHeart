"""Queue inbound messages in channel order without blocking other channels."""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from botheart.schemas.message import ChatMessage

log = logging.getLogger(__name__)


@dataclass
class _ChannelQueue:
    messages: asyncio.Queue[ChatMessage]
    submissions: set[asyncio.Task] = field(default_factory=set)
    worker: asyncio.Task | None = None


class ChannelDispatcher:
    def __init__(self, handle: Callable[[ChatMessage], Awaitable[None]], concurrency: int, capacity: int):
        self._handle = handle
        self._capacity = capacity
        self._slots = asyncio.Semaphore(concurrency)
        self._channels: dict[str, _ChannelQueue] = {}
        self._closed = False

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
        try:
            while not channel.messages.empty():
                msg = channel.messages.get_nowait()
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
