"""适配器抽象基类 — 所有平台适配器必须实现此接口。"""
from __future__ import annotations

from abc import ABC, abstractmethod

from botheart.core.bus import EVENT_MESSAGE_RECEIVED, EventBus
from botheart.schemas.message import (
    ChatChannel,
    ChatMessage,
    OutgoingMessage,
    Platform,
    PlatformProfile,
    Segment,
)


class Adapter(ABC):
    """平台适配器：负责收发消息并归一化为内部模型。"""

    platform: Platform

    def __init__(self, bus: EventBus) -> None:
        self.bus = bus

    async def _dispatch(self, msg: ChatMessage) -> None:
        """把收到的消息交给事件总线（编排器监听）。"""
        await self.bus.emit(EVENT_MESSAGE_RECEIVED, msg)

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    async def send(self, channel: ChatChannel, segments: list[Segment]) -> OutgoingMessage:
        """发送消息，返回带平台回执的出站消息。"""

    @abstractmethod
    async def get_profile(self) -> PlatformProfile:
        """返回平台侧 bot 账号信息与连接状态。"""

    async def send_file(self, channel: ChatChannel, name: str, b64: str) -> bool:
        """发送文件附件（沙箱产出等）。不支持的平台保持默认返回 False。"""
        return False


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, Adapter] = {}

    def register(self, adapter: Adapter) -> None:
        self._adapters[adapter.platform.value] = adapter

    def get(self, platform: Platform) -> Adapter | None:
        return self._adapters.get(platform.value)

    def all(self) -> list[Adapter]:
        return list(self._adapters.values())

    def by_platform(self) -> dict[str, Adapter]:
        return dict(self._adapters)
