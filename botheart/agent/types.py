"""编排器内部类型。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass
class AgentTurn:
    """一条对话轮次。"""

    role: Literal["user", "assistant", "system"]
    content: str
    ts: float = 0.0
    sender_name: str = ""  # 群聊中区分说话人（私聊为空）
    id: str = ""
    sender_id: str = ""
    platform_msg_id: str = ""
    reply_to_name: str = ""
    reply_to_id: str = ""
    origin: str = ''
    attachment_evidence: list[dict[str, str]] = field(default_factory=list)


@dataclass
class AgentResult:
    """一次完整回复的产物。"""

    text: str = ""
    parts: list[str] = field(default_factory=list)  # 拆条后的分段回复
    tool_calls: int = 0
    model: str = ""
    latency_ms: int = 0
