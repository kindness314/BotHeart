"""成长相关模型：经历与其可见范围。

经历（Experience）是原始互动账本：每条都有唯一来源键、所属 episode、主体角色与
可见范围。它独立于 memories：不把 assistant 的话当用户事实，也不提供 self 特权。
"""
from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


class ExperienceActor(str, Enum):
    USER = "user"  # 对方说的话
    SELF = "self"  # 心自己说的话（不是公开事实）
    TOOL = "tool"  # 真实发生的工具行动


class GrowthContext(BaseModel):
    """可见范围：必须同时带人物与当前通道。

    群聊上下文（channel_key 为群）不会加载某人与心的私聊经历；私有经历也不会作为
    global 记忆返回。
    """

    person_id: str
    channel_key: str


class Experience(BaseModel):
    id: str
    source_key: str  # 唯一来源键（消息为 msg:<message_id>），幂等摄取依据
    episode_id: str  # 同通道相邻互动 ≤30 分钟归同一 episode
    actor: ExperienceActor = ExperienceActor.USER
    person_id: str = ""  # 关系范围；群聊/无法归属时为空，由 channel_key 界定
    channel_key: str
    content: str = ""
    outcome: str = ""  # 行动结果（succeeded/failed/denied），对话经历为空
    occurred_at: float = Field(default=0.0)
    invalidated_at: float = 0.0  # >0 表示来源已撤回，不再作为有效证据


class ReflectionSubject(str, Enum):
    SELF = "self"  # 关于心自己的认识
    OTHER = "other"  # 关于对方的认识


class ReflectionProposal(BaseModel):
    """模型返回的一条候选认识（只描述观察，不携带任何人格/原则更新指令）。

    未知字段一律拒绝：模型不能借多出来的字段要求“写原则”“改人设”。
    """

    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=400)
    evidence_ids: list[str] = Field(min_length=1)
    subject: ReflectionSubject
    scope: str = "relation"
    counterevidence_ids: list[str] = Field(default_factory=list)


class GrowthItem(BaseModel):
    """成长条目：本轮只会是 candidate；revision 随证据/状态变更单调递增。"""

    id: str
    person_id: str = ""
    channel_key: str
    content: str
    subject: ReflectionSubject = ReflectionSubject.SELF
    scope: str = "relation"
    status: str = "candidate"  # 本轮只写 candidate
    revision: int = 1
    created_at: float = 0.0
    updated_at: float = 0.0
    evidence_ids: list[str] = Field(default_factory=list)  # 支持证据
    counterevidence_ids: list[str] = Field(default_factory=list)  # 反例
