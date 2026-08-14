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
from typing import Any

log = logging.getLogger(__name__)


class LocalEmbedder:
    """fastembed 本地嵌入封装（异步接口，与 LLMClient.embed 签名一致）。"""

    def __init__(self, model: str = "BAAI/bge-small-zh-v1.5") -> None:
        self.model_name = model
        self._embedder: Any = None
        self.available = False

    def _ensure(self) -> bool:
        """惰性初始化 fastembed；任何失败都标记不可用并降级。"""
        if self._embedder is not None:
            return True
        try:
            from fastembed import TextEmbedding
        except ImportError:
            log.warning("未安装 fastembed（pip install fastembed），本地嵌入不可用，降级 SQLite")
            return False
        try:
            self._embedder = TextEmbedding(model_name=self.model_name)
            self.available = True
            log.info("本地嵌入模型就绪: %s", self.model_name)
        except Exception:
            log.warning("本地嵌入模型加载失败（%s），降级 SQLite", self.model_name, exc_info=True)
            return False
        return True

    async def embed(self, texts: list[str]) -> list[list[float]] | None:
        """向量化文本；不可用或失败返回 None（调用方降级，不抛异常）。"""
        if not self._ensure():
            return None
        try:
            return await asyncio.to_thread(
                lambda: [v.tolist() for v in self._embedder.embed(texts)]
            )
        except Exception:
            log.warning("本地嵌入调用失败，降级 SQLite", exc_info=True)
            return None
