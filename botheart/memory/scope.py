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
    if not binding:
        return [channel_key]
    persons = await related_person_ids(db, person_id)
    if binding["person_id"] not in persons:
        return []
    marks = ",".join("?" for _ in persons)
    rows = await db.query(f"SELECT platform,external_id FROM bindings WHERE person_id IN ({marks})", tuple(persons))
    return sorted({channel_key, *(f"{r['platform']}:private:{r['external_id']}" for r in rows)})


async def resolve_sources(db: DB, person_id: str, channel_key: str, source_ids: list[str]) -> list[dict]:
    if not isinstance(source_ids, list) or len(source_ids) > 30 or any(not isinstance(s, str) for s in source_ids):
        raise ValueError("来源必须是最多 30 个 message:id 或 experience:id")
    channels = set(await visible_channels(db, person_id, channel_key))
    unique_ids = list(dict.fromkeys(source_ids))
    if not unique_ids:
        return []
    parsed: list[tuple[str, str, str]] = []
    msg_ids: list[str] = []
    exp_ids: list[str] = []
    for source_id in unique_ids:
        kind, separator, record_id = source_id.partition(":")
        if not separator or not record_id or kind not in {"message", "experience"}:
            raise ValueError("来源必须是 message:id 或 experience:id")
        parsed.append((source_id, kind, record_id))
        if kind == "message":
            msg_ids.append(record_id)
        else:
            exp_ids.append(record_id)
    msg_map: dict[str, dict] = {}
    if msg_ids:
        marks = ",".join("?" for _ in msg_ids)
        for row in await db.query(
            f"SELECT id,channel_key,role AS actor,content,ts AS occurred_at "
            f"FROM messages WHERE id IN ({marks}) AND COALESCE(recalled_at,0)=0 AND COALESCE(restored_at,0)=0",
            tuple(msg_ids),
        ):
            msg_map[row["id"]] = row
    exp_map: dict[str, dict] = {}
    if exp_ids:
        marks = ",".join("?" for _ in exp_ids)
        for row in await db.query(
            f"SELECT id,channel_key,actor,content,outcome,occurred_at FROM experiences e "
            f"WHERE id IN ({marks}) AND COALESCE(invalidated_at,0)=0 AND NOT EXISTS "
            f"(SELECT 1 FROM experience_sources s LEFT JOIN messages m ON m.id=s.message_id "
            f"WHERE s.experience_id=e.id AND (m.id IS NULL OR COALESCE(m.recalled_at,0)>0 OR COALESCE(m.restored_at,0)>0))",
            tuple(exp_ids),
        ):
            exp_map[row["id"]] = row
    out = []
    for source_id, kind, record_id in parsed:
        row = msg_map.get(record_id) if kind == "message" else exp_map.get(record_id)
        if not row or row["channel_key"] not in channels:
            raise ValueError("来源不存在、已撤回或不在本会话可见范围")
        out.append({**row, "source_id": source_id})
    return out
