import time
from typing import Any

from botheart.core.db import DB, dumps_json, loads_json
from botheart.memory.experience import redact_secrets
from botheart.schemas.message import ChatChannel, ChatMessage, Segment

_SAFE_PLUGIN_EVENTS_KEY = "plugin:recent_safe_events"
_SAFE_EVENT_MAX_ITEMS = 30
_SAFE_EVENT_TTL_S = 48 * 3600


async def record_feature_message(
    db: DB, channel: ChatChannel, text: str, segments: list[Segment], receipt: str, *, origin: str,
) -> bool:
    outgoing = ChatMessage(platform=channel.platform, channel=channel, sender_id='self',
                           sender_name='', raw_text=text, is_self=True)
    return bool(await db.execute_mod(
        "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, segments_json,"
        " ts, platform_msg_id, plugin_derived, origin)"
        " SELECT ?,?,'assistant',?,?,?,?,?,?,1,? WHERE NOT EXISTS"
        " (SELECT 1 FROM messages WHERE channel_key=? AND role='assistant' AND platform_msg_id=? AND ?<>'')",
        (outgoing.id, channel.key(), redact_secrets(text), outgoing.sender_id, '',
         redact_secrets(dumps_json([segment.model_dump() for segment in segments])), outgoing.timestamp,
         receipt, origin, channel.key(), receipt, receipt),
    ))


async def record_safe_plugin_event(
    db: DB | None,
    channel: ChatChannel | str,
    plugin_name: str,
    summary: str,
    *,
    ts: float | None = None,
) -> None:
    """记录不含敏感正文的插件动作摘要，让心知道发生过该操作但不保存私密原文。"""
    if db is None:
        return
    clean_summary = " ".join(redact_secrets((summary or "").strip()).split())[:160]
    if not clean_summary:
        return
    channel_key = channel.key() if isinstance(channel, ChatChannel) else str(channel or "").strip()
    now = float(ts if ts is not None else time.time())
    cutoff = now - _SAFE_EVENT_TTL_S
    raw = await db.kv_get(_SAFE_PLUGIN_EVENTS_KEY)
    existing = loads_json(raw, []) if raw else []
    if not isinstance(existing, list):
        existing = []
    kept = [
        item for item in existing
        if isinstance(item, dict) and float(item.get("ts") or 0) >= cutoff
    ]
    kept.append({
        "ts": round(now, 3),
        "channel_key": channel_key,
        "plugin": str(plugin_name or "plugin")[:40],
        "summary": clean_summary,
    })
    kept = kept[-_SAFE_EVENT_MAX_ITEMS:]
    await db.kv_set(_SAFE_PLUGIN_EVENTS_KEY, dumps_json(kept))


async def list_recent_safe_plugin_events(
    db: DB | None,
    channel_keys: set[str] | list[str],
    *,
    since_ts: float,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """读取指定通道集合内近期的脱敏插件动作摘要（按时间正序）。"""
    if db is None or not channel_keys:
        return []
    allowed = {str(k) for k in channel_keys if k}
    raw = await db.kv_get(_SAFE_PLUGIN_EVENTS_KEY)
    existing = loads_json(raw, []) if raw else []
    if not isinstance(existing, list):
        return []
    matched = [
        item for item in existing
        if isinstance(item, dict)
        and str(item.get("channel_key") or "") in allowed
        and float(item.get("ts") or 0) >= since_ts
        and str(item.get("summary") or "").strip()
    ]
    matched.sort(key=lambda item: float(item.get("ts") or 0))
    return matched[-max(1, int(limit)):]
