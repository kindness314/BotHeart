"""自主记忆与工作资料共享的来源可见范围。"""
from __future__ import annotations

from botheart.core.db import DB


async def related_person_ids(db: DB, person_id: str) -> list[str]:
    if not person_id:
        return []
    rows = await db.query(
        "SELECT CASE WHEN person_a=? THEN person_b ELSE person_a END AS id "
        "FROM identity_links WHERE person_a=? OR person_b=?", (person_id, person_id, person_id))
    return sorted({person_id, *(row["id"] for row in rows)})


async def visible_channels(db: DB, person_id: str, channel_key: str) -> list[str]:
    parts = channel_key.split(":", 2)
    if len(parts) != 3 or parts[1] != "private" or not person_id:
        return [channel_key] if channel_key else []
    binding = await db.query_one("SELECT person_id FROM bindings WHERE platform=? AND external_id=?",
                                 (parts[0], parts[2]))
    if not binding or binding["person_id"] != person_id:
        return [channel_key]
    persons = await related_person_ids(db, person_id)
    marks = ",".join("?" for _ in persons)
    rows = await db.query(f"SELECT platform,external_id FROM bindings WHERE person_id IN ({marks})", tuple(persons))
    return sorted({channel_key, *(f"{r['platform']}:private:{r['external_id']}" for r in rows)})


async def resolve_sources(db: DB, person_id: str, channel_key: str, source_ids: list[str]) -> list[dict]:
    if not isinstance(source_ids, list) or len(source_ids) > 30 or any(not isinstance(s, str) for s in source_ids):
        raise ValueError("来源必须是最多 30 个 message:id 或 experience:id")
    channels = await visible_channels(db, person_id, channel_key)
    out = []
    for source_id in dict.fromkeys(source_ids):
        kind, separator, record_id = source_id.partition(":")
        if not separator or not record_id or kind not in {"message", "experience"}:
            raise ValueError("来源必须是 message:id 或 experience:id")
        if kind == "message":
            row = await db.query_one("SELECT id,channel_key,role AS actor,content,ts AS occurred_at "
                                     "FROM messages WHERE id=? AND COALESCE(recalled_at,0)=0", (record_id,))
        else:
            row = await db.query_one("SELECT id,channel_key,actor,content,outcome,occurred_at FROM experiences e "
                                     "WHERE id=? AND COALESCE(invalidated_at,0)=0 AND NOT EXISTS "
                                     "(SELECT 1 FROM experience_sources s LEFT JOIN messages m ON m.id=s.message_id "
                                     "WHERE s.experience_id=e.id AND (m.id IS NULL OR COALESCE(m.recalled_at,0)>0))", (record_id,))
        if not row or row["channel_key"] not in channels:
            raise ValueError("来源不存在、已撤回或不在本会话可见范围")
        out.append({**row, "source_id": source_id})
    return out
