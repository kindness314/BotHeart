"""向量存储 — 基于 Qdrant 的语义检索层，连接失败时安全降级为不可用。"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any, Awaitable, Callable

from botheart.logging import get_logger
from botheart.guardrails import GuardrailBlocked

log = get_logger(__name__)

# qdrant-client 为可选依赖；未安装时整个向量层降级为 no-op，不影响主流程。
try:
    from qdrant_client import AsyncQdrantClient
    from qdrant_client.models import Distance, PointStruct, VectorParams
except ImportError:  # pragma: no cover
    AsyncQdrantClient = None  # type: ignore[assignment,misc]
    Distance = None  # type: ignore[assignment,misc]
    VectorParams = None  # type: ignore[assignment,misc]
    PointStruct = None  # type: ignore[assignment,misc]

EmbedFn = Callable[[list[str]], Awaitable[list[list[float]]]]


def _point_id(memory_id: str) -> uuid.UUID:
    """把任意记忆 id 映射为 Qdrant 合法的 UUID 主键。

    MemoryEntry.id 是 16 位 hex 字符串，不是标准 UUID；Qdrant 的字符串主键
    必须是合法 UUID，因此统一用 uuid5 映射，payload 里始终保留原始 memory_id。
    """
    try:
        return uuid.UUID(memory_id)
    except ValueError:
        return uuid.uuid5(uuid.NAMESPACE_URL, f"botheart:memory:{memory_id}")


class VectorStore:
    """Qdrant 向量存储封装。

    所有方法都容忍失败：连接失败或运行时异常时安全降级（no-op / 空结果），
    保证记忆系统在无向量库环境下仍可完整工作。
    """

    def __init__(self, collection: str, url: str, embed_fn: EmbedFn, probe_timeout: float = 10.0) -> None:
        self.collection = collection
        self.url = url
        self.embed_fn = embed_fn
        self.probe_timeout = probe_timeout
        self.client: Any = None
        self.available = False
        self._dim = 0
        self._init_done = False

    async def init(self) -> None:
        """连接 Qdrant 并确保集合存在；任何失败都降级为不可用（只尝试一次）。"""
        if self._init_done:
            return
        self._init_done = True
        if AsyncQdrantClient is None:
            log.warning("qdrant-client 未安装，向量记忆不可用（降级为纯 SQLite）")
            return
        client: Any = None
        try:
            client = AsyncQdrantClient(url=self.url, timeout=3.0)
            collections = await asyncio.wait_for(client.get_collections(), timeout=3.0)
            probe = await asyncio.wait_for(self.embed_fn(["记忆维度探针"]), timeout=self.probe_timeout)
            dim = len(probe[0]) if probe else 0
            if dim <= 0:
                raise RuntimeError("embed 探针返回空向量")
            names = {c.name for c in collections.collections}
            if self.collection not in names:
                await asyncio.wait_for(
                    client.create_collection(
                        collection_name=self.collection,
                        vectors_config=VectorParams(size=dim, distance=Distance.COSINE),
                    ),
                    timeout=3.0,
                )
            else:
                # 嵌入引擎切换（mock→local/api）后集合维度可能不匹配：旧维度会拒绝写入，
                # 且旧向量对当前引擎不可检索。检测到不匹配则删除重建（旧向量作废）。
                try:
                    info = await asyncio.wait_for(client.get_collection(self.collection), timeout=3.0)
                    existing = info.config.params.vectors
                    old_dim = existing.size if isinstance(existing, VectorParams) else None
                    if old_dim is not None and old_dim != dim:
                        log.warning(
                            "集合 %s 维度 %d 与当前嵌入维度 %d 不匹配，删除重建（旧引擎向量作废）",
                            self.collection,
                            old_dim,
                            dim,
                        )
                        await asyncio.wait_for(client.delete_collection(self.collection), timeout=3.0)
                        await asyncio.wait_for(
                            client.create_collection(
                                collection_name=self.collection,
                                vectors_config=VectorParams(size=dim, distance=Distance.COSINE),
                            ),
                            timeout=3.0,
                        )
                except Exception:
                    log.warning("检查集合维度失败，沿用现有集合", exc_info=True)
            self.client = client
            self._dim = dim
            self.available = True
            log.info("向量库就绪：%s（集合 %s，维度 %d）", self.url, self.collection, dim)
        except GuardrailBlocked:
            self._init_done = False
            if client is not None:
                await client.close()
            raise
        except Exception:
            log.warning(
                "向量库不可用，向量记忆降级为纯 SQLite；"
                "若已配置 API Key 仍如此，请检查嵌入模型是否被服务商支持（如无向量模型的服务需另配嵌入模型）"
            )
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    pass

    async def upsert(self, id: str, vector: list[float], payload: dict) -> None:
        """写入一个向量点；失败仅告警，不抛异常。"""
        if not self.available or self.client is None:
            return
        try:
            point = PointStruct(
                id=_point_id(id),
                vector=vector,
                payload={**payload, "memory_id": id},
            )
            await self.client.upsert(collection_name=self.collection, points=[point])
        except Exception:
            log.warning("向量写入失败: %s", id, exc_info=True)

    async def search(self, vector: list[float], limit: int) -> list[dict]:
        """余弦相似检索，返回 [{"id": 记忆id, "score": 相似度, ...payload}]。"""
        if not self.available or self.client is None:
            return []
        try:
            # qdrant-client 1.12+ 移除 search，改用 query_points；旧版本保留兼容
            if hasattr(self.client, "query_points"):
                resp = await self.client.query_points(
                    collection_name=self.collection,
                    query=vector,
                    limit=limit,
                )
                hits = resp.points
            else:
                hits = await self.client.search(
                    collection_name=self.collection,
                    query_vector=vector,
                    limit=limit,
                )
            results: list[dict] = []
            for h in hits:
                payload = dict(h.payload or {})
                results.append(
                    {
                        "id": payload.get("memory_id", str(h.id)),
                        "score": float(h.score or 0.0),
                        **payload,
                    }
                )
            return results
        except Exception:
            log.warning("向量检索失败", exc_info=True)
            return []

    async def delete(self, ids: list[str]) -> None:
        """按记忆 id 批量删除向量点；失败仅告警。"""
        if not self.available or self.client is None or not ids:
            return
        try:
            await self.client.delete(
                collection_name=self.collection,
                points_selector=[_point_id(i) for i in ids],
            )
        except Exception:
            log.warning("向量删除失败: %s", ids, exc_info=True)
