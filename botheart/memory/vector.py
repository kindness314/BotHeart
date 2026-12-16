"""向量存储 — 基于 Qdrant 的语义检索层，连接失败时安全降级为不可用。"""
from __future__ import annotations

import asyncio
import time
import uuid
from time import monotonic
from typing import Awaitable, Callable

from httpx import TransportError

from botheart.guardrails import GuardrailBlocked
from botheart.logging import get_logger

log = get_logger(__name__)

_QDRANT_TIMEOUT = 3.0
_RETRY_INITIAL_DELAY = 60.0
_RETRY_MAX_DELAY = 600.0

# qdrant-client 为可选依赖；未安装时整个向量层降级为 no-op，不影响主流程。
try:
    from qdrant_client import AsyncQdrantClient
    from qdrant_client.models import Distance, FieldCondition, Filter, MatchAny, PointStruct, UpdateStatus, VectorParams
except ImportError:  # pragma: no cover
    AsyncQdrantClient = None  # type: ignore[assignment,misc]
    Distance = None  # type: ignore[assignment,misc]
    VectorParams = None  # type: ignore[assignment,misc]
    PointStruct = None  # type: ignore[assignment,misc]

EmbedFn = Callable[[list[str]], Awaitable[list[list[float]] | None]]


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
        self.client: AsyncQdrantClient | None = None
        self.available = False
        self._dim = 0
        self._initializing = False
        self._next_retry_at = 0.0
        self._retry_delay = _RETRY_INITIAL_DELAY
        self._recreated = False
        self._recreated_at = 0.0
        self._needs_sync_check = True

    async def init(self) -> None:
        """确认集合与嵌入维度兼容后启用语义检索。"""
        if self.available or self._initializing or monotonic() < self._next_retry_at:
            return
        if AsyncQdrantClient is None:
            self._next_retry_at = float("inf")
            log.warning("qdrant-client 未安装，向量记忆不可用（降级为纯 SQLite）")
            return
        self._initializing = True
        client: AsyncQdrantClient | None = None
        try:
            client = AsyncQdrantClient(url=self.url, timeout=_QDRANT_TIMEOUT, check_compatibility=False)
            collections = await asyncio.wait_for(client.get_collections(), timeout=_QDRANT_TIMEOUT)
            probe = await asyncio.wait_for(self.embed_fn(["记忆维度探针"]), timeout=self.probe_timeout)
            dim = len(probe[0]) if probe else 0
            if dim <= 0:
                raise RuntimeError("embed 探针返回空向量")
            names = {c.name for c in collections.collections}
            if self.collection not in names:
                created = await asyncio.wait_for(
                    client.create_collection(
                        collection_name=self.collection,
                        vectors_config=VectorParams(size=dim, distance=Distance.COSINE),
                    ),
                    timeout=_QDRANT_TIMEOUT,
                )
                if not created:
                    raise RuntimeError("Qdrant 未确认创建向量集合")
                self._recreated = True
                self._recreated_at = time.time()
            else:
                info = await asyncio.wait_for(client.get_collection(self.collection), timeout=_QDRANT_TIMEOUT)
                existing = info.config.params.vectors
                old_dim = existing.size if isinstance(existing, VectorParams) else None
                if old_dim != dim:
                    log.warning(
                        "向量集合 %s 配置不匹配（已有 %s，当前嵌入 %d 维）；保留集合，向量记忆降级为纯 SQLite",
                        self.collection, old_dim if old_dim is not None else "命名向量或无普通向量", dim,
                    )
                    self._defer_retry()
                    return
            self.client = client
            self._dim = dim
            self.available = True
            self._needs_sync_check = True
            self._retry_delay = _RETRY_INITIAL_DELAY
            self._next_retry_at = 0.0
            log.info("向量库就绪（集合 %s，维度 %d）", self.collection, dim)
        except GuardrailBlocked:
            raise
        except Exception:
            self._defer_retry()
            log.warning(
                "向量库不可用，向量记忆降级为纯 SQLite；"
                "若已配置 API Key 仍如此，请检查嵌入模型是否被服务商支持（如无向量模型的服务需另配嵌入模型）"
            )
        finally:
            try:
                if not self.available and client is not None:
                    await self._close_client(client)
            finally:
                self._initializing = False

    def _defer_retry(self) -> None:
        self._next_retry_at = monotonic() + self._retry_delay
        self._retry_delay = min(self._retry_delay * 2, _RETRY_MAX_DELAY)

    async def _close_client(self, client: AsyncQdrantClient) -> None:
        try:
            await asyncio.wait_for(client.close(), timeout=_QDRANT_TIMEOUT)
        except Exception:
            log.debug("关闭向量连接失败", exc_info=True)

    async def _handle_operation_failure(self, client: AsyncQdrantClient, exc: Exception) -> None:
        if self.client is not client:
            return
        # Qdrant 的 HTTP 客户端会包装底层网络异常；P1-07：运行中集合被删返回 404 时立即触发重新初始化与重建回填。
        cause = getattr(exc, "source", exc)
        status = getattr(exc, "status_code", None)
        missing_collection = (
            isinstance(status, int)
            and status == 404
            and ("not found" in str(exc).lower() or "doesn't exist" in str(exc).lower() or self.collection in str(exc))
        )
        if missing_collection:
            log.warning("检测到 Qdrant 向量集合 %s 不存在（404），重置连接以自动重建并回填", self.collection)
            self.available = False
            self.client = None
            self._next_retry_at = 0.0
            self._retry_delay = _RETRY_INITIAL_DELAY
            await self._close_client(client)
            return
        if isinstance(cause, (OSError, TransportError)) or (isinstance(status, int) and 500 <= status < 600):
            self.available = False
            self.client = None
            self._defer_retry()
            await self._close_client(client)

    async def existing_point_ids(self, memory_ids: list[str]) -> tuple[bool, set[str]]:
        """纯读抽样返回给定 memory_ids 中实际存在于 Qdrant 的 ID 集合（P1-F05）。
        返回 `(ok, present_ids)`：ok=False 表示网络/服务异常不可判。
        """
        client = self.client
        if not self.available or client is None or not memory_ids:
            return False, set()
        id_by_point = {str(_point_id(mid)): mid for mid in memory_ids}
        try:
            records = await asyncio.wait_for(
                client.retrieve(
                    collection_name=self.collection,
                    ids=list(id_by_point.keys()),
                    with_payload=False,
                    with_vectors=False,
                ),
                timeout=_QDRANT_TIMEOUT,
            )
            present = {id_by_point[str(rec.id)] for rec in (records or []) if str(rec.id) in id_by_point}
            return True, present
        except Exception as exc:
            await self._handle_operation_failure(client, exc)
            return False, set()

    async def point_count(self) -> int | None:
        """查询当前 Qdrant 集合中的向量点数量，缺失/异常返回 None（P2-06），用于检测集合被清空或重建（R2-13）。"""
        client = self.client
        if not self.available or client is None:
            return None
        try:
            info = await asyncio.wait_for(client.get_collection(self.collection), timeout=_QDRANT_TIMEOUT)
            raw = getattr(info, "points_count", None)
            if raw is None:
                return None
            return int(raw)
        except Exception as exc:
            await self._handle_operation_failure(client, exc)
            return None

    async def upsert(self, id: str, vector: list[float], payload: dict[str, str]) -> bool:
        """只有 Qdrant 确认写入完成才返回 True。"""
        client = self.client
        if not self.available or client is None:
            return False
        try:
            if len(vector) != self._dim:
                return False
            point = PointStruct(
                id=str(_point_id(id)),
                vector=vector,
                payload={"person_id": payload["person_id"], "memory_id": id},
            )
            result = await asyncio.wait_for(
                client.upsert(collection_name=self.collection, points=[point], wait=True),
                timeout=_QDRANT_TIMEOUT,
            )
            return result.status == UpdateStatus.COMPLETED
        except Exception as exc:
            log.warning("向量写入失败")
            await self._handle_operation_failure(client, exc)
            return False

    async def search(
        self,
        vector: list[float],
        limit: int,
        *,
        person_ids: list[str] | None = None,
        source_channels: list[str] | None = None,
        kinds: list[str] | None = None,
    ) -> list[dict]:
        """按归属/来源通道/类型缩小向量候选范围，仅返回记忆 ID 和相似度。"""
        client = self.client
        if not self.available or client is None or person_ids == []:
            return []
        try:
            if len(vector) != self._dim:
                return []
            must: list = []
            if person_ids is not None:
                must.append(FieldCondition(key="person_id", match=MatchAny(any=person_ids)))
            if source_channels:
                must.append(FieldCondition(key="source_channel", match=MatchAny(any=source_channels)))
            if kinds:
                must.append(FieldCondition(key="kind", match=MatchAny(any=kinds)))
            query_filter = Filter(must=must) if must else None
            # 新版客户端用 query_points，旧版用 search，二者过滤参数相同。
            if hasattr(client, "query_points"):
                resp = await asyncio.wait_for(
                    client.query_points(
                        collection_name=self.collection,
                        query=vector,
                        query_filter=query_filter,
                        limit=limit,
                        with_payload=["memory_id"],
                    ),
                    timeout=_QDRANT_TIMEOUT,
                )
                hits = resp.points
            else:
                hits = await asyncio.wait_for(
                    client.search(
                        collection_name=self.collection,
                        query_vector=vector,
                        query_filter=query_filter,
                        limit=limit,
                        with_payload=["memory_id"],
                    ),
                    timeout=_QDRANT_TIMEOUT,
                )
            return [
                {"id": (hit.payload or {}).get("memory_id", str(hit.id)), "score": float(hit.score or 0.0)}
                for hit in hits
            ]
        except Exception as exc:
            log.warning("向量检索失败")
            await self._handle_operation_failure(client, exc)
            return []

    async def delete(self, ids: list[str]) -> bool:
        """只有 Qdrant 确认删除完成或没有待删 ID 才返回 True。"""
        if not ids:
            return True
        client = self.client
        if not self.available or client is None:
            return False
        try:
            result = await asyncio.wait_for(
                client.delete(
                    collection_name=self.collection,
                    points_selector=[str(_point_id(id)) for id in ids],
                    wait=True,
                ),
                timeout=_QDRANT_TIMEOUT,
            )
            return result.status == UpdateStatus.COMPLETED
        except Exception as exc:
            log.warning("向量删除失败（%d 条）", len(ids))
            await self._handle_operation_failure(client, exc)
            return False
