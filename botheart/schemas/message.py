"""统一消息模型：所有平台的消息在此归一化。"""
from __future__ import annotations

import time
import uuid
from enum import Enum

from pydantic import BaseModel, Field

from botheart.schemas.face_map import face_text


class Platform(str, Enum):
    QQ = "qq"
    QQBOT = "qqbot"  # QQ 官方机器人开放平台
    WEIXIN = "weixin"  # 微信 ClawBot
    DISCORD = "discord"
    TELEGRAM = "telegram"
    CONSOLE = "console"  # 终端调试平台
    COMPANION = "companion"


class ChannelType(str, Enum):
    PRIVATE = "private"
    GROUP = "group"


class SegmentType(str, Enum):
    TEXT = "text"
    IMAGE = "image"
    FACE = "face"
    AT = "at"
    REPLY = "reply"
    VOICE = "voice"
    VIDEO = "video"
    RECORD = "record"
    FILE = "file"


class Segment(BaseModel):
    type: SegmentType
    data: dict[str, str] = Field(default_factory=dict)


class ChatChannel(BaseModel):
    """一个会话通道（平台 + 私聊/群聊 + 目标 id）。"""

    platform: Platform
    channel_type: ChannelType
    channel_id: str

    def key(self) -> str:
        return f"{self.platform.value}:{self.channel_type.value}:{self.channel_id}"


class ChatMessage(BaseModel):
    """归一化后的入站消息。"""

    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    platform: Platform
    channel: ChatChannel
    sender_id: str
    sender_name: str
    segments: list[Segment] = Field(default_factory=list)
    raw_text: str = ""
    msg_id: str = ""  # 平台原始消息 id（用于回复引用）
    timestamp: float = Field(default_factory=time.time)
    is_self: bool = False  # 是否机器人自己发出的消息（回声）
    trigger: str = "message"  # 触发方式："message" 普通消息 | "poke" 戳一戳
    mentioned: bool = False  # 群聊中是否 @ 了机器人（adapter 剥离 @ 段去噪后，供触发判定）
    paired_qq: ChatChannel | None = None  # App 服务端校验后绑定的 QQ 私聊会话
    companion_device_id: str = Field(default="", exclude=True)  # 服务端鉴权后的伴侣设备 ID（P1-03）
    companion_screen_context: str = Field(default="", exclude=True)  # 伴侣语音浮层按需附加的当前屏幕文字（不落盘）
    companion_allow_phone_actions: bool = Field(default=False, exclude=True)  # 本轮请求显式声明允许控机通道
    burst_messages: list["ChatMessage"] = Field(default_factory=list, exclude=True)  # 连发聚合保留逐条原始消息身份（#41）


class OutgoingMessage(BaseModel):
    """出站消息。"""

    channel: ChatChannel
    segments: list[Segment] = Field(default_factory=list)
    group_msg_id: str = ""  # 平台回复链 id，用于连续拆分消息保持回复串
    delivery_uncertain: bool = False
    delivery_offline: bool = False  # 首条平台消息请求发出前已确认离线，可安全重试
    delivery_blocked: bool = False  # 平台主动开关关闭，整条消息未尝试发送


class PlatformProfile(BaseModel):
    platform: Platform
    bot_id: str = ""
    bot_name: str = ""
    connected: bool = False


def text_segment(text: str) -> Segment:
    return Segment(type=SegmentType.TEXT, data={"text": text})


def extract_text(segments: list[Segment]) -> str:
    """从分段中提取纯文本（at/引用/图片等非文本段以占位符标注）。"""
    parts: list[str] = []
    for seg in segments:
        if seg.type == SegmentType.TEXT:
            parts.append(seg.data.get("text", ""))
        elif seg.type == SegmentType.AT:
            name = seg.data.get("name")
            parts.append(f"@{name}" if name else "@")
        elif seg.type == SegmentType.REPLY:
            parts.append("[引用]")
        elif seg.type == SegmentType.IMAGE:
            parts.append("[图片]")
        elif seg.type in (SegmentType.VOICE, SegmentType.RECORD):
            parts.append("[语音]")
        elif seg.type == SegmentType.FACE:
            parts.append(face_text(seg.data.get("id", "")))
        elif seg.type == SegmentType.VIDEO:
            parts.append("[视频]")
        elif seg.type == SegmentType.FILE:
            parts.append("[文件]")
    return "".join(parts).strip()
