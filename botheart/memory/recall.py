"""记忆检索 — 向量 + SQLite 混合召回，按综合分排序。"""
from __future__ import annotations

import re
import time
from collections import OrderedDict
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


_EMBED_CACHE_MAX = 512
_QUERY_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]{2,}")
_QUERY_STOPWORDS = frozenset({
    "什么", "怎么", "为什么", "可以", "一下", "我们", "你们", "他们", "这个", "那个",
    "就是", "还是", "没有", "已经", "现在", "知道", "觉得", "应该", "如果", "因为",
    "所以", "但是", "然后", "不过", "请问", "帮忙", "帮我", "今天", "明天", "昨天",
})


def _extract_query_terms(query: str, max_terms: int = 6) -> list[str]:
    """提取用于 SQLite 离线/精确词法召回的关键词（过滤常见虚词，中文长串切出短词干）。"""
    text = (query or "").strip()
    if len(text) < 2:
        return []
    terms: list[str] = []
    seen: set[str] = set()
    for token in _QUERY_TOKEN_RE.findall(text):
        low = token.lower()
        if low in _QUERY_STOPWORDS or low in seen:
            continue
        if len(low) <= 4 or low.isascii():
            seen.add(low)
            terms.append(low)
        else:
            # 中文 5 字及以上短语同时保留原词（<=8字）与 2-3 字切分，兼顾精确短语与部分词匹配
            if len(low) <= 8:
                seen.add(low)
                terms.append(low)
            for size in (3, 2):
                for i in range(0, len(low) - size + 1, size):
                    sub = low[i : i + size]
                    if sub not in _QUERY_STOPWORDS and sub not in seen:
                        seen.add(sub)
                        terms.append(sub)
                        if len(terms) >= max_terms:
                            return terms
        if len(terms) >= max_terms:
            break
    return terms


def _lexical_score(entry: MemoryEntry, terms: list[str]) -> float:
    """轻量词法相关性打分（0.0~0.75），用于向量离线或专有名词精确召回补强。"""
    if not terms:
        return 0.0
    haystack = f"{entry.subject} {entry.content}".lower()
    hits = sum(1 for t in terms if t in haystack)
    if not hits:
        return 0.0
    return min(0.75, 0.35 + 0.40 * (hits / len(terms)))


class MemoryRecallService:
    """综合检索。

    query 非空且向量可用：向量 top-k + SQLite 候选（最近 + 高重要性）合并去重，
    按 0.5*sim + 0.3*importance + 0.2*recency 排序取 limit；新鲜度取创建和最后访问中较近者，命中条目 touch。
    query 为空（或向量不可用）：退化为纯重要性/最近排序，供人设背景、主动对话使用。
    传入 channel_key 且为群聊时：本人记忆只取该群来源，另保留 global；私聊不收紧。
    返回的条目不含 embedding（省内存）。
    """

    def __init__(self, db: DB, store: MemoryStore, vector: VectorStore) -> None:
        self.db = db
        self.store = store
        self.vector = vector
        self._embed_cache: OrderedDict[str, list[float]] = OrderedDict()

    @staticmethod
    def _is_group_channel(channel_key: str) -> bool:
        """通道 key 形如 platform:type:id；只有明确的 group 才启用群聊收紧。"""
        parts = (channel_key or "").split(":")
        return len(parts) >= 2 and parts[1] == "group"

    async def _sqlite_candidates(
        self, r: MemoryRecall, limit: int, channel_key: str = "", terms: list[str] | None = None
    ) -> list[MemoryEntry]:
        """SQLite 候选：最近创建或访问 + 高重要性两组查询的并集（按 id 去重）。"""
        where: list[str] = []
        params: list[Any] = []
        if r.person_id == "global":
            where.append("person_id=?")
            params.append("global")
        else:
            where.append("(person_id=? OR person_id='global')")
            params.append(r.person_id)
        if self._is_group_channel(channel_key):
            # 先按来源拒绝：明确 private/其他群来源的 global 即使标了 manual/bot 也不能进群。
            # 群聊只允许：本群来源的本人记忆；本群来源的 global；或来源为空且明确
            # manual/bot 的全局公开项。空来源本身不等于公开。
            where.append(
                "((person_id=? AND source_channel=?) OR "
                "(person_id='global' AND (source_channel=? OR "
                "(source_channel='' AND source_type IN ('manual','bot')))))"
            )
            params.extend([r.person_id, channel_key, channel_key])
        elif channel_key:
            # 无通道的内部召回保持原义；有通道时，其他 private 或 group 来源的 global 不得跨会话泄露。
            where.append(
                "(person_id!='global' OR source_channel='' OR source_channel=?)"
            )
            params.append(channel_key)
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
            f"SELECT * FROM memories WHERE {cond}"
            " ORDER BY MAX(COALESCE(created_at,0), COALESCE(last_access_at,0)) DESC, created_at DESC LIMIT ?",
            (*params, limit),
        )
        important = await self.db.query(
            f"SELECT * FROM memories WHERE {cond}"
            " ORDER BY importance DESC, created_at DESC LIMIT ?",
            (*params, limit),
        )
        lexical: list[dict] = []
        terms = _extract_query_terms(r.query or "") if terms is None else terms
        if terms:
            instr_clauses = " OR ".join("(INSTR(LOWER(content), ?) > 0 OR INSTR(LOWER(subject), ?) > 0)" for _ in terms)
            instr_params: list[Any] = []
            for t in terms:
                instr_params.extend([t, t])
            lexical = await self.db.query(
                f"SELECT * FROM memories WHERE {cond} AND ({instr_clauses})"
                " ORDER BY importance DESC, created_at DESC LIMIT ?",
                (*params, *instr_params, limit),
            )
        merged: dict[str, MemoryEntry] = {}
        for row in [*lexical, *recent, *important]:
            entry = entry_from_row(row)
            merged.setdefault(entry.id, entry)
        return list(merged.values())

    @staticmethod
    def _eligible(entry: MemoryEntry, request: MemoryRecall, channel_key: str = "") -> bool:
        """召回资格：状态有效、归属与来源可见、类型与重要性达标。

        SQL 候选已按同一契约筛选，向量命中可能带回跨人物/跨通道或其他人的记忆，
        或已删除/superseded/archived 的旧版本，故合并后、排名前统一复查。
        """
        if entry.status != "active":
            return False
        if request.person_id == "global":
            if entry.person_id != "global":
                return False
        elif entry.person_id not in (request.person_id, "global"):
            return False
        if MemoryRecallService._is_group_channel(channel_key):
            # 群聊不读私聊/其他群来源的本人记忆。global 先按来源拒绝：明确 private
            # 或其他群来源的 global 即使标了 manual/bot 也不当公开；只允许本群来源，
            # 或来源为空且明确 manual/bot 的全局公开项。
            if entry.person_id == "global":
                if entry.source_channel and entry.source_channel != channel_key:
                    return False
                if entry.source_channel != channel_key and entry.source_type not in ("manual", "bot"):
                    return False
            elif entry.source_channel != channel_key:
                return False
        elif channel_key and entry.person_id == "global":
            # 有通道时：来自其他私聊或其他群聊的 global 记忆一律隔离，只允许无来源全局或同源通道
            if entry.source_channel and entry.source_channel != channel_key:
                return False
        if request.kinds and entry.kind not in request.kinds:
            return False
        return entry.importance >= request.min_importance

    @staticmethod
    def _recency(last_used_at: float, now: float) -> float:
        """自创建或最后访问起，每经过一个配置的半衰期，新鲜度减半。"""
        half_life = settings.memory_recency_halflife_days * 86400
        return 2 ** (-max(0.0, now - last_used_at) / half_life)

    async def embed_query(self, query: str) -> list[float]:
        """为同一轮的不同召回范围生成一次向量；空输入/过短文本/离线不请求，命中 LRU 缓存直接复用。"""
        text = (query or "").strip()
        if len(text) < 2 or not self.vector.available:
            return []
        cached = self._embed_cache.get(text)
        if cached is not None:
            self._embed_cache.move_to_end(text)
            return cached
        try:
            vectors = await self.vector.embed_fn([text])
            vec = vectors[0] if vectors else []
            if vec:
                self._embed_cache[text] = vec
                if len(self._embed_cache) > _EMBED_CACHE_MAX:
                    self._embed_cache.popitem(last=False)
            return vec
        except GuardrailBlocked:
            raise
        except Exception:
            log.warning("召回查询向量化失败，退化为 SQLite 候选", exc_info=True)
            return []

    async def recall(
        self, r: MemoryRecall, *, query_embedding: list[float] | None = None,
        touched_ids: set[str] | None = None, channel_key: str = "",
    ) -> list[MemoryEntry]:
        """召回记忆；群聊按本群/公开来源收紧，私聊来源 global 仅同源私聊可见。"""
        limit = r.limit or settings.memory_recall_k
        k = max(limit * 2, 10)

        # 候选池：id -> (entry, sim)，sim 仅在向量命中时有值
        pool: dict[str, tuple[MemoryEntry, float]] = {}

        query_text = (r.query or "").strip()
        if query_text and self.vector.available:
            try:
                vector = query_embedding if query_embedding is not None else await self.embed_query(query_text)
                if vector:
                    person_ids = ["global"] if r.person_id == "global" else [r.person_id, "global"]
                    hits = await self.vector.search(vector, k, person_ids=person_ids)
                    entries = await self.store.get_many([hit["id"] for hit in hits if hit.get("id")])
                    for hit in hits:
                        entry = entries.get(hit.get("id", ""))
                        if entry is None:
                            continue  # 向量里有但 SQLite 已删，跳过
                        sim = max(0.0, min(1.0, float(hit.get("score", 0.0))))
                        pool[entry.id] = (entry, sim)
            except GuardrailBlocked:
                raise
            except Exception:
                log.warning("向量召回失败，退化为 SQLite 候选", exc_info=True)

        query_terms = _extract_query_terms(query_text)
        for entry in await self._sqlite_candidates(r, k, channel_key, terms=query_terms):
            if entry.id not in pool:
                pool[entry.id] = (entry, _lexical_score(entry, query_terms))
            elif query_terms and pool[entry.id][1] == 0.0:
                pool[entry.id] = (entry, _lexical_score(entry, query_terms))

        # 向量命中可能带回跨人物/跨通道或已失效的记忆，排名前统一复查召回资格
        pool = {i: v for i, v in pool.items() if self._eligible(v[0], r, channel_key)}

        now = time.time()

        def rank(item: tuple[MemoryEntry, float]) -> float:
            entry, sim = item
            return (
                0.5 * sim
                + 0.3 * entry.importance
                + 0.2 * self._recency(max(entry.created_at, entry.last_access_at), now)
            )

        ranked = sorted(pool.values(), key=rank, reverse=True)[:limit]
        results: list[MemoryEntry] = []
        to_touch: list[str] = []
        for entry, sim in ranked:
            # 防止马太效应：带查询词时，无相似度/词法命中且已被访问过的兜底条不反复刷 recency
            should_touch = (not query_text) or (sim > 0.0) or (entry.access_count == 0)
            if should_touch and (touched_ids is None or entry.id not in touched_ids):
                to_touch.append(entry.id)
                if touched_ids is not None:
                    touched_ids.add(entry.id)
            entry.embedding = None  # 返回结果不含向量，省内存
            results.append(entry)
        if to_touch:
            await self.store.touch_many(to_touch)
        return results
