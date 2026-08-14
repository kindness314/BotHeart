"""记忆模型。"""
from __future__ import annotations

import time
import uuid
from enum import Enum

from pydantic import BaseModel, Field


class MemoryKind(str, Enum):
    CORE = "core"  # 关于自己/家人的稳定事实，几乎不衰减
    EPISODIC = "episodic"  # 事件性记忆：发生过的事
    SEMANTIC = "semantic"  # 语义性记忆：知识、偏好、总结


class MemoryEntry(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:16])
    person_id: str = "global"  # "global" 表示关于 bot 自己的记忆
    kind: MemoryKind = MemoryKind.EPISODIC
    content: str
    importance: float = 0.5  # 0~1，重要性评分，决定是否被记住/遗忘
    tags: list[str] = Field(default_factory=list)
    created_at: float = Field(default_factory=time.time)
    last_access_at: float = 0.0
    access_count: int = 0
    source_channel: str = ""  # 来源通道 key
    source_message_id: str = ""  # 来源消息 id（可多个，逗号分隔；便于回溯原文）
    subject: str = ""  # 记忆主题（实体名：关于谁/什么），支持按主题提取
    status: str = "active"  # active / superseded / archived（版本链状态）
    supersedes_id: str = ""  # 取代的旧记忆 id（同主题新记忆覆盖旧记忆，形成版本链）
    source_type: str = ""  # 生成方式：manual / ingest / summary / compaction
    confidence: float = 1.0  # 置信度（0~1）：用户明说=1，LLM 总结按重要性折算
    embedding: list[float] | None = None  # 向量，可空（向量库不可用时降级）


class MemoryRecall(BaseModel):
    query: str = ""
    person_id: str = "global"
    kinds: list[MemoryKind] | None = None
    limit: int = 6
    min_importance: float = 0.0
