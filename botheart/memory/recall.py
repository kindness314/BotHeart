"""记忆检索 — 向量 + SQLite 混合召回，按综合分排序。"""
from __future__ import annotations

import math
import time
from typing import Any

from botheart.config import settings
from botheart.core.db import DB
from botheart.logging import get_logger
from botheart.guardrails import GuardrailBlocked
from botheart.schemas.memory import MemoryEntry, MemoryRecall

from botheart.memory.store import MemoryStore, entry_from_row
from botheart.memory.vector import VectorStore

log = get_logger(__name__)

# recency 半衰期：由 settings.memory_recency_halflife_days 决定


class MemoryRecallService:
    """综合检索。

    query 非空且向量可用：向量 top-k + SQLite 候选（最近 + 高重要性）合并去重，
    按 0.5*sim + 0.3*importance + 0.2*recency 排序取 limit；命中条目 touch。
    query 为空（或向量不可用）：退化为纯重要性/最近排序，供人设背景、主动对话使用。
    返回的条目不含 embedding（省内存）。
    """

    def __init__(self, db: DB, store: MemoryStore, vector: VectorStore) -> None:
        self.db = db
        self.store = store
        self.vector = vector

    async def _sqlite_candidates(self, r: MemoryRecall, limit: int) -> list[MemoryEntry]:
        """SQLite 候选：最近创建 + 高重要性两组查询的并集（按 id 去重）。"""
        where: list[str] = []
        params: list[Any] = []
        if r.person_id == "global":
            where.append("person_id=?")
            params.append("global")
        else:
            where.append("(person_id=? OR person_id='global')")
            params.append(r.person_id)
        if r.min_importance > 0:
            where.append("importance>=?")
            params.append(r.min_importance)
        if r.kinds:
            placeholders = ",".join("?" * len(r.kinds))
            where.append(f"kind IN ({placeholders})")
            params.extend(k.value for k in r.kinds)
        where.append("status='active'")  # 只召回当前有效版本，避免旧版本记忆错乱
        cond = " AND ".join(where)
        recent = await self.db.query(
            f"SELECT * FROM memories WHERE {cond} ORDER BY created_at DESC LIMIT ?",
            (*params, limit),
        )
        important = await self.db.query(
            f"SELECT * FROM memories WHERE {cond}"
            " ORDER BY importance DESC, created_at DESC LIMIT ?",
            (*params, limit),
        )
        merged: dict[str, MemoryEntry] = {}
        for row in [*recent, *important]:
            entry = entry_from_row(row)
            merged.setdefault(entry.id, entry)
        return list(merged.values())

    @staticmethod
    def _eligible(entry: MemoryEntry, request: MemoryRecall) -> bool:
        """召回资格：状态有效、归属可见、类型与重要性达标。

        SQL 候选已按同一契约筛选，向量命中可能带回跨人物或其他人的记忆，
        或已删除/superseded/archived 的旧版本，故合并后、排名前统一复查。
        """
        if entry.status != "active":
            return False
        if request.person_id == "global":
            if entry.person_id != "global":
                return False
        elif entry.person_id not in (request.person_id, "global"):
            return False
        if request.kinds and entry.kind not in request.kinds:
            return False
        return entry.importance >= request.min_importance

    @staticmethod
    def _recency(created_at: float, now: float) -> float:
        """按创建时间把记忆新鲜度归一化到 0~1（半衰期可配置）。"""
        half_life = settings.memory_recency_halflife_days * 86400
        return math.exp(-max(0.0, now - created_at) / half_life)

    async def embed_query(self, query: str) -> list[float]:
        """为同一轮的不同召回范围生成一次向量；空输入/离线不请求。"""
        text = (query or "").strip()
        if not text or not self.vector.available:
            return []
        try:
            vectors = await self.vector.embed_fn([text])
            return vectors[0] if vectors else []
        except GuardrailBlocked:
            raise
        except Exception:
            log.warning("召回查询向量化失败，退化为 SQLite 候选", exc_info=True)
            return []

    async def recall(
        self, r: MemoryRecall, *, query_embedding: list[float] | None = None,
        touched_ids: set[str] | None = None,
    ) -> list[MemoryEntry]:
        limit = r.limit or settings.memory_recall_k
        k = max(limit * 2, 10)

        # 候选池：id -> (entry, sim)，sim 仅在向量命中时有值
        pool: dict[str, tuple[MemoryEntry, float]] = {}

        query_text = (r.query or "").strip()
        if query_text and self.vector.available:
            try:
                vector = query_embedding if query_embedding is not None else await self.embed_query(query_text)
                if vector:
                    hits = await self.vector.search(vector, k)
                    for hit in hits:
                        entry = await self.store.get(hit["id"])
                        if entry is None:
                            continue  # 向量里有但 SQLite 已删，跳过
                        sim = max(0.0, min(1.0, float(hit.get("score", 0.0))))
                        pool[entry.id] = (entry, sim)
            except GuardrailBlocked:
                raise
            except Exception:
                log.warning("向量召回失败，退化为 SQLite 候选", exc_info=True)

        for entry in await self._sqlite_candidates(r, k):
            pool.setdefault(entry.id, (entry, 0.0))

        # 向量命中可能带回跨人物或已失效的记忆，排名前统一复查召回资格
        pool = {i: v for i, v in pool.items() if self._eligible(v[0], r)}

        now = time.time()

        def rank(item: tuple[MemoryEntry, float]) -> float:
            entry, sim = item
            return (
                0.5 * sim
                + 0.3 * entry.importance
                + 0.2 * self._recency(entry.created_at, now)
            )

        ranked = sorted(pool.values(), key=rank, reverse=True)[:limit]
        results: list[MemoryEntry] = []
        for entry, _sim in ranked:
            if touched_ids is None or entry.id not in touched_ids:
                await self.store.touch(entry.id)
                if touched_ids is not None:
                    touched_ids.add(entry.id)
            entry.embedding = None  # 返回结果不含向量，省内存
            results.append(entry)
        return results
