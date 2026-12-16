"""完整备份与删除来源时的自我连续性数据清理。"""
from __future__ import annotations

import json

from botheart.core.db import DB

# 只允许持久业务表；短期身份关联码及其哈希不属于备份。
_TABLE_ORDER = {
    "self_notes": "created_at, id",
    "self_note_revisions": "note_id, revision",
    "workbench_thread_versions": "id, revision",
    "workbench_skill_versions": "id, revision",
    "person_profile_versions": "id, revision",
    "profile_generation_cache": "person_id, fingerprint",
    "self_reviews": "created_at, id",
    "contact_attempts": "created_at, id",
    "identity_links": "person_a, person_b",
}


async def _present_tables(db: DB) -> set[str]:
    rows = await db.query("SELECT name FROM sqlite_master WHERE type='table'")
    return {row["name"] for row in rows} & _TABLE_ORDER.keys()


async def export_continuity(db: DB) -> dict[str, list[dict]]:
    """模块尚未启动时跳过缺表；已存在的表读取失败则如实报错。"""
    present = await _present_tables(db)
    return {
        table: await db.query(f"SELECT * FROM {table} ORDER BY {order}")
        for table, order in _TABLE_ORDER.items() if table in present
    }


def _references(value, sources: set[str]) -> bool:
    if isinstance(value, str):
        return value in sources
    if isinstance(value, list):
        return any(_references(item, sources) for item in value)
    if isinstance(value, dict):
        return any(_references(item, sources) for item in value.values())
    return False


async def drain_growth_retirements(db: DB, growth, *, ids: list[str] | None = None) -> list:
    if ids is None:
        rows = await db.query('SELECT experience_id FROM pending_growth_retirements ORDER BY rowid LIMIT 200')
        ids = [row['experience_id'] for row in rows]
    if not ids:
        return []
    retired = await growth.retire_for_deleted(ids)
    await db.execute_many('DELETE FROM pending_growth_retirements WHERE experience_id=?', [(ident,) for ident in ids])
    return retired


def _safe_json_loads(raw) -> object:
    if not raw or not isinstance(raw, (str, bytes, bytearray)):
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


async def forget_continuity(db: DB, channel_key: str, message_ids: list[str],
                            experience_ids: list[str]) -> None:
    """任一版本引用已删除来源，就物理清除该记录的整条历史，避免旧版复活。"""
    sources = {f"message:{ident}" for ident in message_ids}
    sources.update(f"experience:{ident}" for ident in experience_ids)
    if not sources:
        return
    async with db.transaction():
        present = await _present_tables(db)
        affected_channels = {channel_key}
        note_ids = set()
        for table, key in (("self_notes", "id"), ("self_note_revisions", "note_id")):
            if table in present:
                for row in await db.query(f"SELECT * FROM {table}"):
                    if _references(_safe_json_loads(row["source_ids_json"]), sources):
                        note_ids.add(row[key])
        for note_id in sorted(note_ids):
            if "self_notes" in present:
                note = await db.query_one("SELECT channel_key FROM self_notes WHERE id=?", (note_id,))
                if note:
                    affected_channels.add(note["channel_key"])
            if "self_note_revisions" in present:
                await db.execute("DELETE FROM self_note_revisions WHERE note_id=?", (note_id,))
            if "self_notes" in present:
                await db.execute("DELETE FROM self_notes WHERE id=?", (note_id,))

        for table, fields in (
            ("workbench_thread_versions", ("source_ids",)),
            ("workbench_skill_versions", ("source_ids", "evidence_ids", "review")),
        ):
            if table not in present:
                continue
            rows = await db.query(f"SELECT * FROM {table}")
            ids = {row["id"] for row in rows
                   if any(_references(_safe_json_loads(row[field]), sources) for field in fields)}
            # 所有版本的会话都可能产生联系记录，不能只取命中的那个版本。
            affected_channels.update(row["channel_key"] for row in rows if row["id"] in ids)
            for ident in sorted(ids):
                await db.execute(f"DELETE FROM {table} WHERE id=?", (ident,))

        if "person_profile_versions" in present:
            profiles = await db.query("SELECT * FROM person_profile_versions")
            profile_ids = set()
            for row in profiles:
                parsed_ids = _safe_json_loads(row["source_ids_json"])
                if _references(parsed_ids, sources) or (row["channel_key"] == channel_key and not parsed_ids):
                    profile_ids.add(row["id"])
            affected_channels.update(row["channel_key"] for row in profiles if row["id"] in profile_ids)
            for ident in sorted(profile_ids):
                await db.execute("DELETE FROM person_profile_versions WHERE id=?", (ident,))

        if "profile_generation_cache" in present:
            for row in await db.query("SELECT person_id,fingerprint,profile_json FROM profile_generation_cache"):
                if _references(_safe_json_loads(row["profile_json"]), sources):
                    await db.execute("DELETE FROM profile_generation_cache WHERE person_id=? AND fingerprint=?",
                                     (row["person_id"], row["fingerprint"]))

        if "self_reviews" in present:
            messages = set(message_ids)
            for row in await db.query("SELECT * FROM self_reviews"):
                if row["message_id"] in messages or _references(_safe_json_loads(row["evidence_json"]), sources):
                    affected_channels.add(row["channel_key"])
                    await db.execute("DELETE FROM self_reviews WHERE id=?", (row["id"],))

        if "contact_attempts" in present:
            # 联系决策可能使用整个会话及续接内容，没有逐条来源索引；保留去重主键和状态。
            for channel in sorted(affected_channels):
                await db.execute("UPDATE contact_attempts SET reason='',text='' WHERE channel_key=?",
                                 (channel,))
