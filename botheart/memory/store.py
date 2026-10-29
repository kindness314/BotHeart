"""记忆存取 — SQLite 为主库，向量库为辅（可用时同步维护）。"""
from __future__ import annotations

import time
from typing import Any

from botheart.core.db import DB, dumps_json, loads_json
from botheart.logging import get_logger
from botheart.guardrails import GuardrailBlocked
from botheart.schemas.memory import MemoryEntry, MemoryKind

from botheart.memory.vector import VectorStore

log = get_logger(__name__)


def entry_from_row(row: dict[str, Any]) -> MemoryEntry:
    """把 memories 表的一行转换为 MemoryEntry（向量不落 SQLite，embedding 恒为 None）。"""
    return MemoryEntry(
        id=row["id"],
        person_id=row["person_id"],
        kind=MemoryKind(row["kind"]),
        content=row["content"],
        importance=row["importance"] or 0.0,
        tags=loads_json(row.get("tags_json"), default=[]) or [],
        created_at=row["created_at"] or 0.0,
        last_access_at=row["last_access_at"] or 0.0,
        access_count=row["access_count"] or 0,
        source_channel=row.get("source_channel") or "",
        source_message_id=row.get("source_message_id") or "",
        subject=row.get("subject") or "",
        status=row.get("status") or "active",
        supersedes_id=row.get("supersedes_id") or "",
        source_type=row.get("source_type") or "",
        confidence=row.get("confidence") or 1.0,
    )


class MemoryStore:
    """记忆存取：写 SQLite，向量可用时同步写入向量库；embedding 失败不阻断主流程。"""

    def __init__(self, db: DB, vector: VectorStore) -> None:
        self.db = db
        self.vector = vector

    # ---- 私有辅助 ----
    def _payload(self, entry: MemoryEntry) -> dict:
        """向量点携带的元信息，便于检索结果直接展示。"""
        return {
            "person_id": entry.person_id,
            "kind": entry.kind.value,
            "importance": entry.importance,
            "content": entry.content,
            "created_at": entry.created_at,
        }

    async def _embed_and_upsert(self, entry: MemoryEntry) -> None:
        """向量可用时对内容做 embedding 并写入向量库；任何失败都不阻断主流程。"""
        if not self.vector.available:
            return
        try:
            vecs = await self.vector.embed_fn([entry.content])
            if vecs:
                entry.embedding = vecs[0]
                await self.vector.upsert(entry.id, entry.embedding, self._payload(entry))
        except GuardrailBlocked:
            raise
        except Exception:
            log.warning("记忆向量化失败（不影响 SQLite 存储）: %s", entry.id, exc_info=True)

    # ---- 增删改查 ----
    async def add(self, entry: MemoryEntry) -> MemoryEntry:
        """写入一条记忆：先落 SQLite，再尝试向量化并 upsert。"""
        await self.db.execute(
            "INSERT INTO memories (id, person_id, kind, content, importance, tags_json,"
            " created_at, last_access_at, access_count, source_channel, source_message_id,"
            " subject, status, supersedes_id, source_type, confidence)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                entry.id,
                entry.person_id,
                entry.kind.value,
                entry.content,
                entry.importance,
                dumps_json(entry.tags),
                entry.created_at,
                entry.last_access_at,
                entry.access_count,
                entry.source_channel,
                entry.source_message_id,
                entry.subject,
                entry.status,
                entry.supersedes_id,
                entry.source_type,
                entry.confidence,
            ),
        )
        await self._embed_and_upsert(entry)
        return entry

    async def get(self, id: str) -> MemoryEntry | None:
        row = await self.db.query_one("SELECT * FROM memories WHERE id=?", (id,))
        return entry_from_row(row) if row else None

    async def update(self, entry: MemoryEntry) -> None:
        await self.db.execute(
            "UPDATE memories SET person_id=?, kind=?, content=?, importance=?,"
            " tags_json=?, source_channel=?, source_message_id=?, subject=?, status=?,"
            " supersedes_id=?, source_type=?, confidence=? WHERE id=?",
            (
                entry.person_id,
                entry.kind.value,
                entry.content,
                entry.importance,
                dumps_json(entry.tags),
                entry.source_channel,
                entry.source_message_id,
                entry.subject,
                entry.status,
                entry.supersedes_id,
                entry.source_type,
                entry.confidence,
                entry.id,
            ),
        )
        await self._embed_and_upsert(entry)

    async def delete(self, id: str) -> None:
        """删除记忆；同步删向量（向量库不可用时自动 no-op）。"""
        await self.db.execute("DELETE FROM memories WHERE id=?", (id,))
        await self.vector.delete([id])

    async def touch(self, id: str) -> None:
        """召回命中时更新最近访问时间与访问次数。"""
        await self.db.execute(
            "UPDATE memories SET last_access_at=?, access_count=access_count+1 WHERE id=?",
            (time.time(), id),
        )

    # ---- 查询 ----
    async def query(
        self,
        person_id: str = "global",
        kind: MemoryKind | str | None = None,
        limit: int = 50,
        min_importance: float = 0.0,
        status: str = "active",
    ) -> list[MemoryEntry]:
        """按条件查询记忆（按创建时间倒序）。

        默认只查 active 记忆（版本链中当前有效版本）；status 传空串可查全部
        （含 superseded/archived，供审计回溯）。指定具体 person_id 时同时包含
        该人的记忆与 global 记忆。
        """
        where: list[str] = []
        params: list[Any] = []
        if person_id == "global":
            where.append("person_id=?")
            params.append("global")
        else:
            where.append("(person_id=? OR person_id='global')")
            params.append(person_id)
        if kind is not None:
            kind_value = kind.value if isinstance(kind, MemoryKind) else str(kind)
            where.append("kind=?")
            params.append(kind_value)
        if min_importance > 0:
            where.append("importance>=?")
            params.append(min_importance)
        if status:
            where.append("status=?")
            params.append(status)
        params.append(limit)
        rows = await self.db.query(
            "SELECT * FROM memories WHERE "
            + " AND ".join(where)
            + " ORDER BY created_at DESC LIMIT ?",
            tuple(params),
        )
        return [entry_from_row(r) for r in rows]

    async def list_recent(
        self,
        kind: MemoryKind | str | None = None,
        limit: int = 20,
    ) -> list[MemoryEntry]:
        """最近创建的记忆（全部人），供固化等场景使用。"""
        if kind is not None:
            kind_value = kind.value if isinstance(kind, MemoryKind) else str(kind)
            rows = await self.db.query(
                "SELECT * FROM memories WHERE kind=? ORDER BY created_at DESC LIMIT ?",
                (kind_value, limit),
            )
        else:
            rows = await self.db.query(
                "SELECT * FROM memories ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        return [entry_from_row(r) for r in rows]
