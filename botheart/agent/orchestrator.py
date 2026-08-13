"""Agent 编排器 — BotHeart 的大脑。

流程：
  消息 → 身份解析 → 插件快速通道 → 上下文构建（人设+情感+记忆+历史）
  → LLM（流式 + 工具循环）→ 人话化拆条发送 → 历史落库 → 记忆摄取（异步）
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime

from botheart.agent.prompts import INITIATOR_PROMPT
from botheart.agent.types import AgentResult, AgentTurn
from botheart.config import settings
from botheart.core.bus import (
    EVENT_AGENT_FINISHED,
    EVENT_AGENT_STARTED,
    EVENT_MESSAGE_RECEIVED,
    EVENT_MESSAGE_SENT,
    EventBus,
)
from botheart.core.db import DB, dumps_json
from botheart.schemas.memory import MemoryEntry, MemoryKind, MemoryRecall
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    Platform,
    SegmentType,
    extract_text,
    text_segment,
)

log = logging.getLogger(__name__)

_MAX_TOOL_ROUNDS = 3


class AgentOrchestrator:
    def __init__(
        self,
        bus: EventBus,
        db: DB,
        llm,
        persona_mgr,
        emotion,
        memory_store,
        recall_svc,
        consolidator,
        plugins,
        sandbox,
        identity,
        adapters,
    ) -> None:
        self.bus = bus
        self.db = db
        self.llm = llm
        self.persona = persona_mgr
        self.emotion = emotion
        self.memory_store = memory_store
        self.recall_svc = recall_svc
        self.consolidator = consolidator
        self.plugins = plugins
        self.sandbox = sandbox
        self.identity = identity
        self.adapters = adapters
        self._self_ids: dict[str, str] = {}  # platform -> bot id

    async def start(self) -> None:
        self.bus.subscribe(EVENT_MESSAGE_RECEIVED, self.handle_message)
        log.info("编排器已就绪")

    # ---------------------------------------------------------------- 入站

    async def handle_message(self, msg: ChatMessage) -> None:
        if msg.is_self:
            return
        try:
            person = await self.identity.resolve(msg.platform, msg.sender_id, msg.sender_name)
            await self._record_channel(msg.channel)
            await self.emotion.observe(msg.raw_text, is_user=True)

            # 插件快速通道：命令与消息规则不经过 LLM（loader 内部构建 ctx）
            if await self.plugins.dispatch_message(msg):
                return

            # 群聊只在被 @ 或提到名字时回复，避免打扰
            if not await self._should_respond(msg):
                return

            await self._reply(msg, person)
        except Exception:
            log.exception("处理消息失败: %s", msg.raw_text[:100])

    async def handle_text(self, text: str) -> str:
        """供 Web 测试台 / 控制台使用：返回完整回复文本（不发送）。"""
        msg = ChatMessage(
            platform=Platform.CONSOLE,
            channel=ChatChannel(
                platform=Platform.CONSOLE,
                channel_type=ChannelType.PRIVATE,
                channel_id="console",
            ),
            sender_id="console_user",
            sender_name="我",
            segments=[text_segment(text)],
            raw_text=text,
        )
        person = await self.identity.resolve(Platform.CONSOLE, "console_user", "我")
        await self.emotion.observe(text, is_user=True)
        result = await self._generate_reply(msg, person)
        await self._save_history(msg, "user")
        return result.text

    async def proactive_message(self, person, channel: ChatChannel) -> None:
        """主动对话：由 Initiator 调度调用。"""
        card = self.persona.get()
        emo = self.emotion.get_state()
        recalls = await self.recall_svc.recall(
            MemoryRecall(query=f"最近和{person.name}的聊天", person_id=person.id, limit=3)
        )
        mem = "\n".join(f"- {e.content}" for e in recalls) or "（还没有太多关于 TA 的记忆）"
        prompt = INITIATOR_PROMPT.format(
            bot_name=card.name, person_name=person.name, memory=mem
        )
        text = await self.llm.chat(
            [{"role": "system", "content": card.speech_style}, {"role": "user", "content": prompt}],
            model=settings.llm_chat_model,
        )
        text = (text or "").strip()
        if not text:
            return
        adapter = self.adapters.get(channel.platform)
        if adapter:
            await adapter.send(channel, [text_segment(text)])
            await self.bus.emit(EVENT_MESSAGE_SENT, {"channel": channel.key(), "text": text})

    # ---------------------------------------------------------------- 核心回复

    async def _reply(self, msg: ChatMessage, person) -> None:
        await self.bus.emit(EVENT_AGENT_STARTED, {"channel": msg.channel.key()})
        t0 = time.time()
        parts: list[str] = []
        sent_any = False

        async def on_part(text: str) -> None:
            """人话化推送：流式产出即发送，按节奏拆条。"""
            nonlocal sent_any
            text = text.strip()
            if not text:
                return
            parts.append(text)
            adapter = self.adapters.get(msg.platform)
            if adapter:
                if not sent_any:
                    await asyncio.sleep(min(0.3 + len(text) * 0.01, 1.2))
                    sent_any = True
                else:
                    await asyncio.sleep(settings.reply_min_interval_s)
                await adapter.send(msg.channel, [text_segment(text)])
                await self.bus.emit(EVENT_MESSAGE_SENT, {"channel": msg.channel.key(), "text": text})

        result = await self._generate_reply(msg, person, on_part=on_part)
        result.latency_ms = int((time.time() - t0) * 1000)

        # 历史落库 + 情感观察（记忆摄取由 consolidator 定期完成）
        await self._save_history(msg, "user")
        reply_text = "".join(parts)
        if reply_text:
            await self._save_history(
                ChatMessage(
                    platform=msg.platform,
                    channel=msg.channel,
                    sender_id=msg.sender_id,
                    sender_name=msg.sender_name,
                    raw_text=reply_text,
                    is_self=True,
                ),
                "assistant",
            )
            await self.emotion.observe(reply_text, is_user=False)

        await self.bus.emit(
            EVENT_AGENT_FINISHED,
            {
                "channel": msg.channel.key(),
                "latency_ms": result.latency_ms,
                "tool_calls": result.tool_calls,
            },
        )
        log.info("回复完成 [%sms, tools=%d]: %s", result.latency_ms, result.tool_calls, reply_text[:60])

    async def _generate_reply(self, msg: ChatMessage, person, on_part=None) -> AgentResult:
        """构建上下文并驱动 LLM（流式 + 工具循环）。

        on_part: 可选回调，成句后立即推送（人话化流式）；为 None 时仅累积返回。
        """
        # 1. 历史
        history = await self._load_history(msg.channel.key())
        messages: list[dict] = [{"role": t.role, "content": t.content} for t in history]
        messages.append({"role": "user", "content": msg.raw_text or "…"})

        # 2. 记忆检索（本人 + 全局）
        recalls = await self.recall_svc.recall(
            MemoryRecall(
                query=msg.raw_text, person_id=person.id, limit=settings.memory_recall_k
            )
        )
        global_recalls = await self.recall_svc.recall(
            MemoryRecall(query=msg.raw_text, person_id="global", limit=3)
        )
        mem_lines = [f"- {e.content}" for e in recalls + global_recalls]
        memory_context = "\n".join(mem_lines) if mem_lines else ""

        # 3. system prompt
        card = self.persona.get()
        emo = self.emotion.get_state()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M %A")
        system = self.persona.build_system_prompt(card, emo, now_str, memory_context)
        sys_msg = {"role": "system", "content": system}

        # 4. 工具
        tools: list[dict] = []
        tools += self.plugins.get_tools()
        if self.sandbox.available:
            sandbox_tool = self.sandbox.as_tool()
            if sandbox_tool:
                tools.append(sandbox_tool)

        # 5. 流式 + 工具循环
        all_content: list[str] = []
        flushed: list[str] = []
        pending = ""

        async def feed(chunk: str) -> None:
            """累积文本；有 on_part 时按句子边界即时推送。"""
            nonlocal pending
            all_content.append(chunk)
            if on_part is None:
                return
            pending += chunk
            while True:
                m = re.search(r"[。！？!?；;\n~…]", pending)
                if not m or len(pending[: m.end()]) < 8:
                    break
                end = m.end()
                sentence, pending = pending[:end], pending[end:]
                if sentence.strip():
                    flushed.append(sentence)
                    await on_part(sentence)

        tool_calls_total = 0
        for _ in range(_MAX_TOOL_ROUNDS):
            round_msgs = [sys_msg] + messages
            round_content: list[str] = []
            round_tools: list[dict] = []
            if tools:
                # 有工具：内容先攒着，等本轮结束确认无工具调用再推流
                stream = self.llm.stream_chat_with_tools(
                    round_msgs, tools, model=settings.llm_think_model
                )
                async for event, payload in stream:
                    if event == "content":
                        round_content.append(payload)
                    elif event == "tool_calls":
                        round_tools = payload
            else:
                # 无工具：流式直通，成句即推
                stream = self.llm.stream_chat(round_msgs, model=settings.llm_chat_model)
                async for chunk in stream:
                    await feed(chunk)
            if round_tools:
                tool_calls_total += len(round_tools)
                messages.append(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {"name": tc["name"], "arguments": tc["arguments"]},
                            }
                            for tc in round_tools
                        ],
                    }
                )
                for tc in round_tools:
                    tool_result = await self._exec_tool(tc["name"], tc["arguments"])
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": tool_result})
                continue  # 执行工具后重入
            if round_content:
                await feed("".join(round_content))
            break  # 无工具调用：完成
        if pending.strip() and on_part is not None:
            flushed.append(pending.strip())
            await on_part(pending.strip())

        text = "".join(all_content).strip()
        result = AgentResult(text=text, tool_calls=tool_calls_total, model=settings.llm_chat_model)
        result.parts = flushed if flushed else self._split_reply(text) if text else []
        return result

    async def _exec_tool(self, name: str, arguments_json: str) -> str:
        try:
            args = json.loads(arguments_json or "{}")
        except json.JSONDecodeError:
            args = {}
        log.info("工具调用: %s %s", name, arguments_json[:120])
        if name == "sandbox_exec" and self.sandbox.available:
            return await self.sandbox.invoke(args.get("code", ""))
        return await self.plugins.invoke_tool(name, arguments_json)

    # ---------------------------------------------------------------- 工具函数

    def _split_reply(self, text: str) -> list[str]:
        """人话化拆条：按句子边界拆，单条不超过 reply_split_len。"""
        max_chunk = settings.reply_split_len
        if len(text) <= max_chunk:
            return [text]
        # 截断超长回复
        if len(text) > settings.reply_max_len:
            cut = text[: settings.reply_max_len]
            text = cut.rsplit("。", 1)[0] + "…" if "。" in cut else cut + "…"
        raw: list[str] = []
        buf = ""
        for ch in text:
            buf += ch
            if ch in "。！？!?；;\n~…" and len(buf) >= 8:
                raw.append(buf)
                buf = ""
        if buf:
            raw.append(buf)
        # 合并碎片（相邻两段都很短时合并）
        merged: list[str] = []
        for p in raw:
            if merged and len(merged[-1]) <= max_chunk * 0.5 and len(p) <= max_chunk * 0.5:
                merged[-1] += p
            else:
                merged.append(p)
        return [p for p in merged if p.strip()] or [text]

    async def _should_respond(self, msg: ChatMessage) -> bool:
        if msg.channel.channel_type == ChannelType.PRIVATE:
            return True
        if msg.platform == Platform.CONSOLE:
            return True
        # 群聊：被 @ 或提到人设名
        self_id = self._self_ids.get(msg.platform.value)
        if not self_id:
            adapter = self.adapters.get(msg.platform)
            if adapter:
                try:
                    profile = await adapter.get_profile()
                    self_id = profile.bot_id
                    self._self_ids[msg.platform.value] = self_id
                except Exception:
                    pass
        for seg in msg.segments:
            if seg.type == SegmentType.AT and self_id and seg.data.get("qq") == self_id:
                return True
        name = self.persona.get().name
        if name and name in msg.raw_text:
            return True
        return False

    async def _record_channel(self, channel: ChatChannel) -> None:
        await self.db.execute(
            "INSERT INTO channels(key, platform, channel_type, channel_id, last_active) "
            "VALUES(?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET last_active=excluded.last_active",
            (channel.key(), channel.platform.value, channel.channel_type.value, channel.channel_id, time.time()),
        )

    async def _save_history(self, msg: ChatMessage, role: str) -> None:
        await self.db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, segments_json, ts) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                msg.id,
                msg.channel.key(),
                role,
                msg.raw_text,
                msg.sender_id,
                msg.sender_name,
                dumps_json([s.model_dump() for s in msg.segments]),
                msg.timestamp,
            ),
        )

    async def _load_history(self, channel_key: str) -> list[AgentTurn]:
        rows = await self.db.query(
            "SELECT role, content, ts FROM messages WHERE channel_key=? AND role IN ('user','assistant') "
            "ORDER BY ts DESC LIMIT ?",
            (channel_key, settings.history_turns * 2),
        )
        turns = [AgentTurn(role=r["role"], content=r["content"] or "", ts=r["ts"]) for r in rows]
        turns.reverse()
        return turns
