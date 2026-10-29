"""LLM 客户端 — OpenAI 兼容接口，支持流式、向量、mock 模式。

无 API key 时自动进入 mock 模式（返回确定性伪回复），保证开箱即用。
"""
from __future__ import annotations

import hashlib
import logging
import math
from contextlib import aclosing
from typing import Any, AsyncIterator

from openai import AsyncOpenAI, BadRequestError

from botheart.config import settings
from botheart.guardrails import GuardrailBlocked, get_guardrails

log = logging.getLogger(__name__)

_MOCK_EMBED_DIM = 64



def _mock_embed(text: str) -> list[float]:
    """确定性伪向量，使无 key 时向量检索仍可工作（测试/离线演示）。"""
    h = hashlib.sha256(text.encode("utf-8")).digest()
    vec: list[float] = []
    for i in range(_MOCK_EMBED_DIM):
        b = h[i % len(h)]
        vec.append((b / 255.0) * 2.0 - 1.0)
    return vec


class LLMClient:
    def __init__(self, base_url: str, api_key: str, mock: bool = False, session_id: str = "") -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.mock = mock or not api_key
        # opencode Go 端点强制 x-opencode-session(每对话一个稳定 ID),其他供应商忽略
        self._session_id = session_id
        if self.mock:
            log.warning("LLM 处于 MOCK 模式(未配置 API Key),回复为模拟内容")
            self._client: AsyncOpenAI | None = None
            self._embed_client: AsyncOpenAI | None = None
        else:
            self._client = AsyncOpenAI(base_url=base_url, api_key=api_key, max_retries=0, default_headers=self._session_headers() or None)
            self._embed_client = AsyncOpenAI(base_url=base_url, api_key=api_key, max_retries=0, default_headers=self._session_headers() or None)
        # token 用量累计:{model: {prompt, completion, calls}},持久化到 kv(60s 周期 + 关停落盘)
        self.usage: dict[str, dict[str, int]] = {}

    def _session_headers(self, session_id: str | None = None) -> dict[str, str]:
        """opencode Go 需要 x-opencode-session;per-request 传值优先,兜底用全局 ID。"""
        sid = session_id or self._session_id
        if sid and "opencode.ai" in (self.base_url or ""):
            return {"x-opencode-session": sid}
        return {}


    def _usage_bucket(self, model: str) -> dict[str, int]:
        return self.usage.setdefault(model, {"prompt": 0, "completion": 0, "calls": 0, "errors": 0})

    def _record_usage(self, model: str, usage: Any) -> None:
        """累加一次调用的 token 用量（usage 为 SDK 的 CompletionUsage，可空）。"""
        if usage is None:
            return
        bucket = self._usage_bucket(model)
        bucket["prompt"] += int(getattr(usage, "prompt_tokens", 0) or 0)
        bucket["completion"] += int(getattr(usage, "completion_tokens", 0) or 0)

    def _record_success(self, model: str) -> None:
        self._usage_bucket(model)["calls"] += 1

    def _record_error(self, model: str) -> None:
        self._usage_bucket(model)["errors"] += 1

    def usage_snapshot(self) -> dict[str, dict[str, int]]:
        """用量快照（供 /api/status 展示）。"""
        return {m: dict(b) for m, b in self.usage.items()}

    def load_usage(self, data: dict[str, dict[str, int]]) -> None:
        """启动时从持久化恢复用量（kv 表读出的 dict；字段缺失按 0 补）。"""
        for model, bucket in (data or {}).items():
            if not isinstance(bucket, dict):
                continue
            self.usage[model] = {
                "prompt": int(bucket.get("prompt", 0) or 0),
                "completion": int(bucket.get("completion", 0) or 0),
                "calls": int(bucket.get("calls", 0) or 0),
                "errors": int(bucket.get("errors", 0) or 0),
            }

    async def _create_stream(self, **kwargs) -> AsyncIterator[Any]:
        """结算流式用量；仅明确拒绝 usage 参数的 400 响应允许兼容重发。"""
        kwargs["stream"] = True
        kwargs["stream_options"] = {"include_usage": True}
        for attempt in range(2):
            created = False
            try:
                async with get_guardrails().request(self.base_url, kwargs["model"], "chat") as call:
                    stream = await self._client.chat.completions.create(**kwargs)
                    created = True
                    try:
                        async for chunk in stream:
                            usage = getattr(chunk, "usage", None)
                            if usage is not None:
                                call.record_usage(usage)
                            yield chunk
                    finally:
                        close = getattr(stream, "close", None)
                        if close is not None:
                            await close()
                return
            except GuardrailBlocked:
                raise
            except Exception as exc:
                if (
                    not created and attempt == 0 and isinstance(exc, BadRequestError)
                    and ("stream_options" in str(exc) or "include_usage" in str(exc))
                    and any(term in str(exc).lower() for term in (
                        "unsupported", "not supported", "unknown parameter", "unrecognized", "unexpected keyword",
                    ))
                ):
                    kwargs.pop("stream_options", None)
                    continue
                raise

    def reconfigure(self, base_url: str, api_key: str, mock: bool = False) -> None:
        """Web 面板热更新配置。"""
        self.base_url = base_url
        self.api_key = api_key
        self.mock = mock or not api_key
        if self.mock:
            self._client = None
            self._embed_client = None
        else:
            self._client = AsyncOpenAI(base_url=base_url, api_key=api_key, max_retries=0, default_headers=self._session_headers() or None)
            self._embed_client = AsyncOpenAI(base_url=base_url, api_key=api_key, max_retries=0, default_headers=self._session_headers() or None)

    # ---- 对话 ----
    async def stream_chat(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
        session_id: str | None = None,
    ) -> AsyncIterator[str]:
        """流式对话,逐 token 产出文本增量。session_id: 按对话稳定(opencode 路由/计量)。"""
        if self.mock:
            reply = self._mock_reply(messages)
            yield reply
            return
        assert self._client is not None
        used_model = model or settings.llm_chat_model
        try:
            stream = self._create_stream(
                model=used_model,
                messages=messages,
                temperature=temperature if temperature is not None else 0.8,
                max_tokens=settings.llm_max_tokens,
                timeout=settings.llm_timeout_s,
                extra_headers=self._session_headers(session_id) or None,
            )
            usage_done = False
            async with aclosing(stream):
                async for chunk in stream:
                    # usage 可在末尾空 choices 或供应商的 finish_reason chunk 上。
                    if not usage_done and getattr(chunk, "usage", None):
                        self._record_usage(used_model, chunk.usage)
                        usage_done = True
                    if not chunk.choices:
                        continue
                    if chunk.choices[0].delta and chunk.choices[0].delta.content:
                        yield chunk.choices[0].delta.content
            self._record_success(used_model)
        except GuardrailBlocked:
            raise
        except Exception:
            self._record_error(used_model)
            raise

    async def chat(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
        session_id: str | None = None,
    ) -> str:
        parts: list[str] = []
        async for p in self.stream_chat(messages, model=model, temperature=temperature, session_id=session_id):
            parts.append(p)
        return "".join(parts)

    # ---- 工具调用（非流式）----
    async def chat_with_tools(
        self,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]],
        model: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """一次对话,支持 function calling。返回 {content, tool_calls}。"""
        if self.mock:
            return {"content": self._mock_reply(messages), "tool_calls": []}
        assert self._client is not None
        used_model = model or settings.llm_think_model
        try:
            async with get_guardrails().request(self.base_url, used_model, "chat") as call:
                resp = await self._client.chat.completions.create(
                    model=used_model,
                    messages=messages,
                    tools=tools,
                    max_tokens=settings.llm_max_tokens,
                    timeout=settings.llm_timeout_s,
                    extra_headers=self._session_headers(session_id) or None,
                )
                call.record_usage(getattr(resp, "usage", None))
                self._record_usage(used_model, getattr(resp, "usage", None))
            msg = resp.choices[0].message
            tool_calls = []
            if msg.tool_calls:
                for tc in msg.tool_calls:
                    tool_calls.append(
                        {
                            "id": tc.id,
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        }
                    )
            self._record_success(used_model)
            return {"content": msg.content or "", "tool_calls": tool_calls}
        except GuardrailBlocked:
            raise
        except Exception:
            self._record_error(used_model)
            raise

    # ---- 向量 ----
    async def embed(self, texts: list[str], model: str | None = None) -> list[list[float]]:
        if self.mock or self._embed_client is None:
            return [_mock_embed(t) for t in texts]
        used_model = model or settings.llm_embed_model
        try:
            async with get_guardrails().request(self.base_url, used_model, "embed") as call:
                resp = await self._embed_client.embeddings.create(
                    model=used_model,
                    input=texts,
                    timeout=settings.llm_timeout_s,
                )
                call.record_usage(getattr(resp, "usage", None))
                self._record_usage(used_model, getattr(resp, "usage", None))
            self._record_success(used_model)
            return [d.embedding for d in resp.data]
        except GuardrailBlocked:
            raise
        except Exception:
            self._record_error(used_model)
            raise

    # ---- mock 回复 ----
    def _mock_reply(self, messages: list[dict[str, str]]) -> str:
        user_msgs = [m["content"] for m in messages if m["role"] == "user"]
        last = user_msgs[-1] if user_msgs else ""
        preview = last if len(last) <= 40 else last[:40] + "…"
        return f"（模拟回复）你说的是「{preview}」对吧？当前是演示模式，在管理面板配置好 API Key 后我就能真正回答你啦~"

    async def stream_chat_with_tools(
        self,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]],
        model: str | None = None,
        temperature: float | None = None,
        session_id: str | None = None,
    ) -> AsyncIterator[tuple[str, Any]]:
        """流式对话 + 工具调用。

        产出事件：("content", str) 实时文本增量；("tool_calls", list[dict])
        在流结束时产出一次（若模型请求了工具）。内容与工具调用同时出现时，
        以工具调用为准（本轮内容丢弃），调用方应执行工具后重入。
        """
        if self.mock:
            yield ("content", self._mock_reply(messages))
            return
        assert self._client is not None
        used_model = model or settings.llm_think_model
        try:
            stream = self._create_stream(
                model=used_model,
                messages=messages,
                tools=tools,
                temperature=temperature if temperature is not None else 0.8,
                max_tokens=settings.llm_max_tokens,
                timeout=settings.llm_timeout_s,
                extra_headers=self._session_headers(session_id) or None,
            )
            pending: dict[int, dict[str, str]] = {}
            usage_done = False
            async with aclosing(stream):
                async for chunk in stream:
                    if not usage_done and getattr(chunk, "usage", None):
                        self._record_usage(used_model, chunk.usage)
                        usage_done = True
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            idx = tc.index
                            slot = pending.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                            if tc.id:
                                slot["id"] = tc.id
                            if tc.function and tc.function.name:
                                slot["name"] += tc.function.name
                            if tc.function and tc.function.arguments:
                                slot["arguments"] += tc.function.arguments
                    if delta.content:
                        yield ("content", delta.content)
            if pending:
                yield (
                    "tool_calls",
                    [
                        {"id": s["id"], "name": s["name"], "arguments": s["arguments"]}
                        for s in pending.values()
                    ],
                )
            self._record_success(used_model)
        except GuardrailBlocked:
            raise
        except Exception:
            self._record_error(used_model)
            raise


def cosine_sim(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)
