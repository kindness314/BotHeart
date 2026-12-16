"""终端调试适配器：在控制台收发消息，本地无 QQ 也能测试。"""
from __future__ import annotations

import asyncio
import sys

from botheart.adapters.base import Adapter
from botheart.core.bus import EventBus
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    OutgoingMessage,
    Platform,
    PlatformProfile,
    Segment,
    extract_text,
    text_segment,
)

_CONSOLE_USER = "console_user"


class ConsoleAdapter(Adapter):
    platform = Platform.CONSOLE

    def __init__(self, bus: EventBus) -> None:
        super().__init__(bus)
        self.running = False
        self._task: asyncio.Task | None = None
        self.last_texts: list[str] = []  # 最近发送的文本（供 Web 测试台回显插件回复）

    async def start(self) -> None:
        self.running = True
        self._task = asyncio.create_task(self._read_loop())
        print("[BotHeart] 控制台模式：直接输入文字与机器人对话，输入 /quit 退出")

    async def _read_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while self.running:
            try:
                line = await loop.run_in_executor(None, sys.stdin.readline)
            except Exception:
                break
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            if line == "/quit":
                self.running = False
                break
            msg = ChatMessage(
                platform=Platform.CONSOLE,
                channel=ChatChannel(
                    platform=Platform.CONSOLE,
                    channel_type=ChannelType.PRIVATE,
                    channel_id="console",
                ),
                sender_id=_CONSOLE_USER,
                sender_name="我",
                segments=[text_segment(line)],
                raw_text=line,
            )
            await self._dispatch(msg)

    async def stop(self) -> None:
        self.running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def send(self, channel: ChatChannel, segments: list[Segment]) -> OutgoingMessage:
        text = extract_text(segments)
        print(f"[BotHeart] {text}")
        self.last_texts.append(text)
        # 防无界增长：只保留最近 200 条（供 Web 测试台回显）
        if len(self.last_texts) > 200:
            del self.last_texts[:-200]
        return OutgoingMessage(channel=channel, segments=segments)

    async def send_file(self, channel: ChatChannel, name: str, b64: str) -> bool:
        """测试通道无文件能力，记录占位文本表示已收到。"""
        text = f"[文件] {name}"
        print(f"[BotHeart] {text}")
        self.last_texts.append(text)
        return True

    async def get_profile(self) -> PlatformProfile:
        return PlatformProfile(
            platform=Platform.CONSOLE,
            bot_id="console",
            bot_name="BotHeart",
            connected=self.running,
        )
