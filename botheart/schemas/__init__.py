"""核心数据模型。"""
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    OutgoingMessage,
    Platform,
    PlatformProfile,
    Segment,
    SegmentType,
)
from botheart.schemas.persona import EmotionState, PersonaCard
from botheart.schemas.memory import MemoryEntry, MemoryKind, MemoryRecall
from botheart.schemas.identity import Person, PlatformBinding

__all__ = [
    "Platform",
    "ChannelType",
    "SegmentType",
    "Segment",
    "ChatChannel",
    "ChatMessage",
    "OutgoingMessage",
    "PlatformProfile",
    "PersonaCard",
    "EmotionState",
    "MemoryEntry",
    "MemoryKind",
    "MemoryRecall",
    "Person",
    "PlatformBinding",
]
