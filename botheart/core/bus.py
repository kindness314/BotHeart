"""异步事件总线 — 模块间解耦通信。"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)

Handler = Callable[[Any], Awaitable[None]]

# ---- 事件名常量 ----
EVENT_MESSAGE_RECEIVED = "message.received"
EVENT_MESSAGE_SENT = "message.sent"
EVENT_MESSAGE_RECALLED = "message.recalled"
EVENT_QQ_REQUEST = "qq.request"  # OneBot request 事件（好友/群申请），payload 为归一化 dict
EVENT_AGENT_STARTED = "agent.started"
EVENT_AGENT_FINISHED = "agent.finished"
EVENT_MEMORY_CREATED = "memory.created"
EVENT_PERSONA_CHANGED = "persona.changed"
EVENT_PLUGIN_LOADED = "plugin.loaded"
EVENT_PLUGIN_UNLOADED = "plugin.unloaded"
EVENT_INITIATOR_TRIGGER = "initiator.trigger"
EVENT_APPROVAL_REQUESTED = "approval.requested"
EVENT_APPROVAL_DECIDED = "approval.decided"
EVENT_APPROVAL_RESULT = "approval.result"
EVENT_ADAPTER_CONNECTED = "adapter.connected"  # payload: {"platform": "qq"}
EVENT_ADAPTER_DISCONNECTED = "adapter.disconnected"  # payload: {"platform": "qq"}


class EventBus:
    def __init__(self) -> None:
        self._subs: dict[str, list[Handler]] = defaultdict(list)

    def subscribe(self, event: str, handler: Handler) -> None:
        """订阅事件。handler 接收一个 payload 参数。"""
        self._subs[event].append(handler)

    def unsubscribe(self, event: str, handler: Handler) -> None:
        if event in self._subs and handler in self._subs[event]:
            self._subs[event].remove(handler)

    async def emit(self, event: str, payload: Any = None) -> list[BaseException]:
        """发布事件并返回订阅者的异常。"""
        handlers = list(self._subs.get(event, []))
        if not handlers:
            return []
        results = await asyncio.gather(
            *(self._safe_call(h, event, payload) for h in handlers),
            return_exceptions=True,
        )
        errors = [result for result in results if isinstance(result, BaseException)]
        for r in errors:
            log.error('事件 %s 处理器异常: %s', event, repr(r), exc_info=r)
        return errors

    async def _safe_call(self, handler: Handler, event: str, payload: Any) -> None:
        await handler(payload)
