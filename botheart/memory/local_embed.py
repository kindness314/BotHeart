"""本地嵌入引擎 — 基于 fastembed（ONNX Runtime），离线可用。

解决「LLM 供应商无嵌入模型」的场景（如 OpenCode Go 订阅）：用本地
bge 中文小模型做向量化，无需外部嵌入 API。模型首次使用自动下载，
国内网络可通过 HF_ENDPOINT=https://hf-mirror.com 环境变量走镜像。

任何初始化 / 调用失败都会安全降级：available=False，embed() 返回 None，
由上层（VectorStore / MemoryStore）走纯 SQLite 检索。
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any

from botheart.config import settings

log = logging.getLogger(__name__)

_INIT_RETRY_COOLDOWN_S = 60.0


class LocalEmbedder:
    """fastembed 本地嵌入封装（异步接口，与 LLMClient.embed 签名一致）。"""

    def __init__(self, model: str = "BAAI/bge-small-zh-v1.5") -> None:
        self.model_name = model
        self._embedder: Any = None
        self.available = False
        self._lock = asyncio.Lock()
        self._infer_lock = threading.Lock()
        self._last_failed_at: float = 0.0

    def _init_sync(self) -> Any:
        from fastembed import TextEmbedding

        cache_dir = Path(settings.data_dir) / "fastembed_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        return TextEmbedding(model_name=self.model_name, cache_dir=str(cache_dir))

    async def _ensure(self) -> bool:
        """异步惰性初始化 fastembed；在工作线程加载模型，失败后带冷却降级。"""
        if self._embedder is not None:
            return True
        now = time.monotonic()
        if self._last_failed_at and now - self._last_failed_at < _INIT_RETRY_COOLDOWN_S:
            return False
        async with self._lock:
            if self._embedder is not None:
                return True
            now = time.monotonic()
            if self._last_failed_at and now - self._last_failed_at < _INIT_RETRY_COOLDOWN_S:
                return False
            try:
                self._embedder = await asyncio.to_thread(self._init_sync)
                self.available = True
                self._last_failed_at = 0.0
                log.info("本地嵌入模型就绪: %s", self.model_name)
                return True
            except ImportError:
                self._last_failed_at = time.monotonic()
                log.warning("未安装 fastembed（pip install fastembed），本地嵌入不可用，降级 SQLite")
                return False
            except Exception:
                self._last_failed_at = time.monotonic()
                log.warning("本地嵌入模型加载失败（%s），降级 SQLite", self.model_name, exc_info=True)
                return False

    async def embed(self, texts: list[str]) -> list[list[float]] | None:
        """向量化文本；不可用或失败返回 None（调用方降级，不抛异常）。"""
        if not await self._ensure():
            return None
        try:
            def _run() -> list[list[float]]:
                with self._infer_lock:
                    return [v.tolist() for v in self._embedder.embed(texts)]
            return await asyncio.to_thread(_run)
        except Exception:
            log.warning("本地嵌入调用失败，降级 SQLite", exc_info=True)
            return None
