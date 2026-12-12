"""记忆存取 — SQLite 为主库，向量库为辅（可用时同步维护）。"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator, Sequence
from typing import Any

from botheart.core.db import DB, dumps_json, loads_json
from botheart.logging import get_logger
from botheart.guardrails import GuardrailBlocked
from botheart.schemas.memory import MemoryEntry, MemoryKind

from botheart.memory.vector import VectorStore

log = get_logger(__name__)

RESTORED_MEMORY_KEY_PREFIX = "memory:restored:"
_VECTOR_WORK_LIMIT = 200
_EMBED_BATCH_SIZE = 32
_PENDING_EMBED = "id=? AND person_id=? AND content=? AND status='active' AND embedded_at=0"


def _id_batches(ids: Sequence[str]) -> Iterator[tuple[str, ...]]:
    for start in range(0, len(ids), _VECTOR_WORK_LIMIT):
        yield tuple(ids[start : start + _VECTOR_WORK_LIMIT])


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
    """SQLite 保存记忆和同步进度，Qdrant 恢复后继续处理未完成的操作。"""

    def __init__(self, db: DB, vector: VectorStore) -> None:
        self.db = db
        self.vector = vector
        self._vector_write_lock = asyncio.Lock()

    # ---- 私有辅助 ----
    async def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        try:
            vectors = await self.vector.embed_fn(texts)
        except GuardrailBlocked:
            raise
        except Exception:
            log.warning("记忆向量化失败（%d 条待重试）", len(texts))
            return []
        if vectors is None or len(vectors) != len(texts):
            log.warning("记忆向量化结果数量不匹配（%d 条待重试）", len(texts))
            return []
        return vectors

    async def _upsert_pending(
        self,
        id: str,
        person_id: str,
        content: str,
        vector: list[float],
        *,
        source_channel: str = "",
        kind: str = "",
    ) -> bool:
        if not vector:
            return False
        params = (id, person_id, content)
        # 与向量删除串行；SQLite 仍可随时删除或编辑记忆。
        async with self._vector_write_lock:
            if not await self.db.query_one(f"SELECT 1 FROM memories WHERE {_PENDING_EMBED}", params):
                return False
            payload = {"person_id": person_id, "source_channel": source_channel, "kind": kind}
            if not await self.vector.upsert(id, vector, payload):
                return False
            return bool(await self.db.execute_mod(
                f"UPDATE memories SET embedded_at=? WHERE {_PENDING_EMBED}", (time.time(), *params),
            ))

    async def _embed_and_upsert(self, entry: MemoryEntry) -> None:
        if not self.vector.available or (self.db is not None and self.db.in_transaction) or entry.status != "active":
            return
        params = (entry.id, entry.person_id, entry.content)
        if self.db is not None and not await self.db.query_one(f"SELECT 1 FROM memories WHERE {_PENDING_EMBED}", params):
            return
        vectors = await self._embed_batch([entry.content])
        if vectors and await self._upsert_pending(
            *params, vectors[0], source_channel=entry.source_channel, kind=entry.kind.value
        ):
            entry.embedding = vectors[0]

    async def _reset_stale_embedded_on_rebuild(self, batch_limit: int) -> int:
        """检测 Qdrant 集合被重建为空后，分批重置 SQLite 中过期 embedded_at 以便限速回填（R2-13）。"""
        recreated = bool(getattr(self.vector, "_recreated", False))
        now = time.time()
        last_check = float(getattr(self, "_last_rebuild_check_at", 0.0) or 0.0)
        if not recreated and now - last_check < 300.0:
            return 0
        self._last_rebuild_check_at = now
        point_count_fn = getattr(self.vector, "point_count", None)
        if not callable(point_count_fn):
            return 0
        pts = await point_count_fn()
        if pts is None or pts > 0:
            if recreated and pts is not None and pts > 0:
                self.vector._recreated = False
            return 0
        # 集合当前为空：所有 SQLite 标记 embedded_at>0 的有效记忆均已不在集合内，
        # 一次性清零标记后由 backfill_vectors(limit) 按批限速回填，避免首批写入后 pts>0 导致后续遗漏。
        stale = await self.db.query_one(
            "SELECT COUNT(*) AS c FROM memories WHERE status='active' AND embedded_at>0"
        )
        stale_count = int((stale or {}).get("c") or 0)
        if stale_count <= 0:
            if recreated:
                self.vector._recreated = False
            return 0
        reset_n = await self.db.execute_mod(
            "UPDATE memories SET embedded_at=0 WHERE status='active' AND embedded_at>0"
        )
        if reset_n:
            log.warning(
                "检测到 Qdrant 向量集合为空但 SQLite 有 %d 条历史已向量记忆，已重置 %d 条待分批限速回填",
                stale_count, reset_n,
            )
        if recreated:
            self.vector._recreated = False
        return reset_n

    async def backfill_vectors(self, limit: int = _VECTOR_WORK_LIMIT) -> int:
        """回填一批待同步的 active 记忆，返回本次确认并登记的条数。"""
        if not self.vector.available or self.db.in_transaction or limit <= 0:
            return 0
        await self._reset_stale_embedded_on_rebuild(limit)
        rows = await self.db.query(
            "SELECT id, person_id, content, source_channel, kind FROM memories WHERE status='active' AND embedded_at=0"
            " ORDER BY created_at, id LIMIT ?",
            (min(limit, _VECTOR_WORK_LIMIT),),
        )
        completed = 0
        for start in range(0, len(rows), _EMBED_BATCH_SIZE):
            batch = rows[start : start + _EMBED_BATCH_SIZE]
            vectors = await self._embed_batch([row["content"] for row in batch])
            if not vectors:
                continue
            for row, vector in zip(batch, vectors, strict=True):
                completed += await self._upsert_pending(
                    row["id"],
                    row["person_id"],
                    row["content"],
                    vector,
                    source_channel=row.get("source_channel") or "",
                    kind=row.get("kind") or "",
                )
        return completed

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

    async def get_many(self, ids: Sequence[str]) -> dict[str, MemoryEntry]:
        """批量按 ID 读取记忆，消除召回时的 N+1 查询。"""
        unique_ids = tuple(dict.fromkeys(i for i in ids if i))
        if not unique_ids:
            return {}
        out: dict[str, MemoryEntry] = {}
        for batch in _id_batches(unique_ids):
            placeholders = ",".join("?" * len(batch))
            rows = await self.db.query(
                f"SELECT * FROM memories WHERE id IN ({placeholders})", batch,
            )
            for row in rows:
                entry = entry_from_row(row)
                out[entry.id] = entry
        return out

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
        if entry.status == "active":
            await self._embed_and_upsert(entry)
        else:
            await self.drain_vector_deletions(ids=[entry.id])

    async def restore(self, id: str) -> bool:
        """恢复归档记忆并保护它免于再次自动归档；向量由后台回填。"""
        async with self.db.transaction():
            updated = await self.db.execute_mod(
                "UPDATE memories SET status='active' WHERE id=? AND status='archived'", (id,),
            )
            if updated:
                await self.db.kv_set(RESTORED_MEMORY_KEY_PREFIX + id, "1")
        return bool(updated)

    async def delete(self, id: str) -> None:
        """删除记忆，事务提交后尽力同步删除向量。"""
        await self.delete_rows([id])
        await self.drain_vector_deletions(ids=[id])

    async def delete_rows(self, ids: Sequence[str]) -> int:
        """只修改 SQLite；删除触发器在同一事务写入向量删除队列。"""
        if not ids:
            return 0
        removed = 0
        async with self.db.transaction():
            for batch in _id_batches(ids):
                placeholders = ",".join("?" * len(batch))
                removed += await self.db.execute_mod(f"DELETE FROM memories WHERE id IN ({placeholders})", batch)
                await self.db.execute(
                    f"DELETE FROM kv WHERE key IN ({placeholders})",
                    tuple(RESTORED_MEMORY_KEY_PREFIX + id for id in batch),
                )
        return removed

    async def pending_vector_deletions(self, ids: Sequence[str]) -> int:
        """返回指定记忆尚待删除的向量数。"""
        count = 0
        for batch in _id_batches(tuple(dict.fromkeys(ids))):
            placeholders = ",".join("?" * len(batch))
            rows = await self.db.query(
                f"SELECT COUNT(*) AS n FROM memory_vector_deletions WHERE memory_id IN ({placeholders})", batch,
            )
            count += rows[0]["n"]
        return count

    async def drain_vector_deletions(
        self, limit: int = _VECTOR_WORK_LIMIT, *, ids: Sequence[str] | None = None,
    ) -> int:
        """提交后投递一批删除，保留所有未获 Qdrant 确认的记录。"""
        if not self.vector.available or self.db.in_transaction or limit <= 0 or (ids is not None and not ids):
            return 0
        limit = min(limit, _VECTOR_WORK_LIMIT)
        async with self._vector_write_lock:
            pending = []
            if ids is None:
                pending = await self.db.query(
                    "SELECT memory_id FROM memory_vector_deletions ORDER BY rowid LIMIT ?", (limit,),
                )
            else:
                for batch in _id_batches(tuple(dict.fromkeys(ids))):
                    placeholders = ",".join("?" * len(batch))
                    pending.extend(await self.db.query(
                        f"SELECT memory_id FROM memory_vector_deletions WHERE memory_id IN ({placeholders})"
                        " ORDER BY rowid LIMIT ?", (*batch, limit - len(pending)),
                    ))
                    if len(pending) == limit:
                        break
            if not pending:
                return 0
            confirmed = [row["memory_id"] for row in pending]
            if not await self.vector.delete(confirmed):
                return 0
            placeholders = ",".join("?" * len(confirmed))
            await self.db.execute(
                f"DELETE FROM memory_vector_deletions WHERE memory_id IN ({placeholders})", tuple(confirmed),
            )
            return len(confirmed)

    async def touch(self, id: str) -> None:
        """召回命中时更新最近访问时间与访问次数。"""
        await self.touch_many([id])

    async def touch_many(self, ids: Sequence[str]) -> None:
        """批量更新召回命中的最近访问时间与访问次数，减少 SQLite 写锁争用。"""
        unique_ids = tuple(dict.fromkeys(i for i in ids if i))
        if not unique_ids:
            return
        now = time.time()
        for batch in _id_batches(unique_ids):
            placeholders = ",".join("?" * len(batch))
            await self.db.execute(
                f"UPDATE memories SET last_access_at=?, access_count=access_count+1 WHERE id IN ({placeholders})",
                (now, *batch),
            )

    # ---- 查询 ----
    async def query(
        self,
        person_id: str = "global",
        kind: MemoryKind | str | None = None,
        limit: int = 50,
        min_importance: float = 0.0,
        status: str = "active",
        source_channel: str | None = None,
        *, include_global: bool = True,
    ) -> list[MemoryEntry]:
        """按条件查询记忆（按创建时间倒序）。

        默认只查 active 记忆（版本链中当前有效版本）；status 传空串可查全部
        （含 superseded/archived，供审计回溯）。指定具体 person_id 时同时包含
        该人的记忆与 global 记忆。source_channel 非 None 时只查该来源通道，
        供群聊命令在 SQL 层收紧，避免先截断再过滤导致本群记忆被私聊记录挤掉。
        """
        where: list[str] = []
        params: list[Any] = []
        if person_id == "global" or not include_global:
            where.append("person_id=?")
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
        if source_channel is not None:
            where.append("source_channel=?")
            params.append(source_channel)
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
