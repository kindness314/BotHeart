"""统一的拥有者与后台私聊推送授权判定（单一事实来源，供插件与核心模块复用）。"""
from __future__ import annotations

import inspect
from typing import Any

from botheart.config import settings
from botheart.schemas.message import ChannelType, ChatChannel, Platform


async def is_bound_or_configured_owner(db: Any, platform: str, account: str) -> bool:
    """判定 (platform, account) 是否为数据库已绑定拥有者或配置拥有者。"""
    if not platform or not account:
        return False
    if db is not None:
        binding = await db.query_one(
            "SELECT is_owner FROM bindings WHERE platform=? AND external_id=? LIMIT 1",
            (platform, account),
        )
        if binding is not None and bool(binding.get("is_owner")):
            return True
    return bool(settings.matches_owner(platform, account))


async def bg_private_channel_allowed(ctx: Any, db: Any, channel: ChatChannel) -> bool:
    """后台主动推送前 fail-closed 复核私聊约束、拥有者归属、通道开关与发送权限（兼容同步/异步回调）。"""
    if db is None or channel is None or channel.channel_type != ChannelType.PRIVATE:
        return False
    if channel.platform != Platform.CONSOLE:
        if not await is_bound_or_configured_owner(db, channel.platform.value, channel.channel_id):
            return False
    ch_flag = await db.kv_get(channel.key())
    if ch_flag is not None and ch_flag != "0":
        return False
    perm = getattr(ctx, "send_permission", None)
    if callable(perm):
        try:
            allowed = perm(channel)
            if inspect.isawaitable(allowed):
                allowed = await allowed
            if not allowed:
                return False
        except Exception:
            return False
    return True
