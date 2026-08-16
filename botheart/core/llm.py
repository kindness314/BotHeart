"""LLM 客户端 — OpenAI 兼容接口，支持流式、向量、mock 模式。

无 API key 时自动进入 mock 模式（返回确定性伪回复），保证开箱即用。
"""
from __future__ import annotations

import hashlib
import logging
import math
from typing import Any, AsyncIterator

from openai import AsyncOpenAI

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
    def __init__(self, base_url: str, api_key: str, mock: bool = False) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.mock = mock or not api_key
        if self.mock:
            log.warning("LLM 处于 MOCK 模式（未配置 API Key），回复为模拟内容")
            self._client: AsyncOpenAI | None = None
            self._embed_client: AsyncOpenAI | None = None
        else:
            self._client = AsyncOpenAI(base_url=base_url, api_key=api_key)
            self._embed_client = AsyncOpenAI(base_url=base_url, api_key=api_key)

    def reconfigure(self, base_url: str, api_key: str, mock: bool = False) -> None:
        """Web 面板热更新配置。"""
        self.base_url = base_url
        self.api_key = api_key
        self.mock = mock or not api_key
        if self.mock:
            self._client = None
            self._embed_client = None
        else:
            self._client = AsyncOpenAI(base_url=base_url, api_key=api_key)
            self._embed_client = AsyncOpenAI(base_url=base_url, api_key=api_key)

    # ---- 对话 ----
    async def stream_chat(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
    ) -> AsyncIterator[str]:
        """流式对话，逐 token 产出文本增量。"""
        if self.mock:
            reply = self._mock_reply(messages)
            yield reply
            return
        assert self._client is not None
        stream = await self._client.chat.completions.create(
            model=model or "gpt-4o-mini",
            messages=messages,
            temperature=temperature if temperature is not None else 0.8,
            stream=True,
        )
        async for chunk in stream:
            if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content

    async def chat(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
    ) -> str:
        parts: list[str] = []
        async for p in self.stream_chat(messages, model=model, temperature=temperature):
            parts.append(p)
        return "".join(parts)

    # ---- 工具调用（非流式）----
    async def chat_with_tools(
        self,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]],
        model: str | None = None,
    ) -> dict[str, Any]:
        """一次对话，支持 function calling。返回 {content, tool_calls}。"""
        if self.mock:
            return {"content": self._mock_reply(messages), "tool_calls": []}
        assert self._client is not None
        resp = await self._client.chat.completions.create(
            model=model or "gpt-4o",
            messages=messages,
            tools=tools,
        )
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
        return {"content": msg.content or "", "tool_calls": tool_calls}

    # ---- 向量 ----
    async def embed(self, texts: list[str], model: str | None = None) -> list[list[float]]:
        if self.mock or self._embed_client is None:
            return [_mock_embed(t) for t in texts]
        resp = await self._embed_client.embeddings.create(
            model=model or "text-embedding-3-small",
            input=texts,
        )
        return [d.embedding for d in resp.data]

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
        stream = await self._client.chat.completions.create(
            model=model or "gpt-4o",
            messages=messages,
            tools=tools,
            temperature=temperature if temperature is not None else 0.8,
            stream=True,
        )
        pending: dict[int, dict[str, str]] = {}
        async for chunk in stream:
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


def cosine_sim(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)
