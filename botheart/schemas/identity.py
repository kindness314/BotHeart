"""跨平台身份模型。"""
from __future__ import annotations

import time
import uuid

from pydantic import BaseModel, Field

from botheart.schemas.message import Platform


class PlatformBinding(BaseModel):
    """一个平台账号绑定。"""

    platform: Platform
    external_id: str
    name: str = ""
    is_owner: bool = False  # 是否拥有者


class Person(BaseModel):
    """一个人：跨平台绑定的身份主体。QQ 里的"我"和 Discord 里的"我"是同一个人。"""

    id: str = Field(default_factory=lambda: "p_" + uuid.uuid4().hex[:8])
    name: str
    note: str = ""  # 关于这个人的备注
    bindings: list[PlatformBinding] = Field(default_factory=list)
    created_at: float = Field(default_factory=time.time)
    last_active_at: float = Field(default_factory=time.time)
