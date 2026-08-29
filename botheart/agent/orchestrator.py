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
from collections import deque
from datetime import datetime

from botheart.agent.prompts import COMPACTION_PROMPT, INITIATOR_PROMPT
from botheart.agent.types import AgentResult, AgentTurn
from botheart.config import settings
from botheart.core.bus import (
    EVENT_AGENT_FINISHED,
    EVENT_AGENT_STARTED,
    EVENT_APPROVAL_DECIDED,
    EVENT_MESSAGE_RECEIVED,
    EVENT_MESSAGE_RECALLED,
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
    Segment,
    SegmentType,
    text_segment,
)

log = logging.getLogger(__name__)

_COMPACT_UPTO_PREFIX = "compacted:"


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
        approval,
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
        self.approval = approval
        self._self_ids: dict[str, str] = {}  # platform -> bot id
        self._started = False
        self._quoted: dict[str, dict] = {}  # msg_id -> 引用消息信息（含 is_bot），防重复查询
        self._compact_locks: dict[str, asyncio.Lock] = {}
        self._channel_locks: dict[str, asyncio.Lock] = {}  # 同通道串行处理，防并发回复错乱
        self._last_reply_ts: dict[str, float] = {}  # 通道 -> 最近回复时间（冷却限流）
        self._reply_history: dict[str, "collections.deque"] = {}  # 通道 -> 最近回复时间戳（分钟限流）
    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.bus.subscribe(EVENT_MESSAGE_RECEIVED, self.handle_message)
        self.bus.subscribe(EVENT_APPROVAL_DECIDED, self._on_approval_decided)
        self.bus.subscribe(EVENT_MESSAGE_RECALLED, self._on_message_recalled)
        log.info("编排器已就绪")
    # ---------------------------------------------------------------- 入站
    async def handle_message(self, msg: ChatMessage) -> None:
        """入口：同通道消息串行处理（防并发回复乱序/历史竞态），再交给内部处理。"""
        if msg.is_self:
            return
        lock = self._channel_locks.setdefault(msg.channel.key(), asyncio.Lock())
        async with lock:
            await self._handle_message_locked(msg)

    async def _handle_message_locked(self, msg: ChatMessage) -> None:
        try:
            person = await self.identity.resolve(msg.platform, msg.sender_id, msg.sender_name)
            await self._record_channel(msg.channel)

            # 戳一戳：直接触发回复（不经过插件/群聊门槛），像真人被戳一样回应
            if msg.trigger == "poke":
                await self._reply(msg, person)
                return

            await self.emotion.observe(msg.raw_text, is_user=True)

            # 插件快速通道：命令与消息规则不经过 LLM（loader 内部构建 ctx）
            if await self.plugins.dispatch_message(msg):
                return

            # 群聊只在被 @、提到名字、或回复（引用）机器人消息时回复，避免打扰
            if not await self._should_respond(msg):
                return

            await self._reply(msg, person)
        except Exception:
            log.exception("处理消息失败: %s", msg.raw_text[:100])

    async def handle_text(self, text: str) -> str:
        """供 Web 测试台 / 控制台使用：返回完整回复文本（不发送）。"""
        text = (text or "")[: settings.max_message_chars]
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
        if result.text:
            # 与 _reply_inner 一致：assistant 回复也落库并观察（否则多轮测试对话
            # LLM 看不到自己上轮回复，上下文残缺）
            await self._save_history(
                ChatMessage(
                    platform=msg.platform,
                    channel=msg.channel,
                    sender_id=msg.sender_id,
                    sender_name=msg.sender_name,
                    raw_text=result.text,
                    is_self=True,
                ),
                "assistant",
            )
            await self.emotion.observe(result.text, is_user=False)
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
            temperature=settings.llm_temperature,
        )
        text = (text or "").strip()
        if not text:
            return
        adapter = self.adapters.get(channel.platform)
        if adapter:
            await adapter.send(channel, [text_segment(text)])
            await self.bus.emit(EVENT_MESSAGE_SENT, {"channel": channel.key(), "text": text})
        # 落库为 assistant 历史：用户回复时上下文里有 bot 的主动问候（连贯性）
        await self._save_history(
            ChatMessage(
                platform=channel.platform,
                channel=channel,
                sender_id=person.id,
                sender_name=person.name,
                raw_text=text,
                is_self=True,
            ),
            "assistant",
        )

    # ---------------------------------------------------------------- 核心回复
    async def _reply(self, msg: ChatMessage, person) -> None:
        if msg.trigger != "poke" and await self._rate_limited(msg.channel.key()):
            log.info("限流：跳过 %s 的回复", msg.channel.key())
            return
        await self.bus.emit(EVENT_AGENT_STARTED, {"channel": msg.channel.key()})
        t0 = time.time()
        parts: list[str] = []
        sent_any = False
        try:
            await self._reply_inner(msg, person, t0, parts, sent_any)
        finally:
            # 引用缓存用完即删，防止无限增长
            self._quoted.pop(msg.msg_id, None)

    async def _reply_inner(
        self, msg: ChatMessage, person, t0: float, parts: list[str], sent_any: bool
    ) -> None:
        """原 _reply 主体：流式生成、短句合并拆条发送、首条引用、情绪表情、历史落库。"""
        is_group = msg.channel.channel_type == ChannelType.GROUP
        quoted = self._quoted.get(msg.msg_id)


        send_buf: list[str] = []

        async def flush_send() -> None:
            """合并缓冲发送：群聊首条带引用；超长按 reply_split_len 切分。"""
            nonlocal sent_any
            if not send_buf:
                return
            text = "".join(send_buf)
            send_buf.clear()
            chunks = self._split_reply(text) if len(text) > settings.reply_split_len else [text]
            adapter = self.adapters.get(msg.platform)
            for i, chunk in enumerate(chunks):
                is_first = not sent_any  # 仅整条回复的第一条带引用
                if is_first:
                    await asyncio.sleep(min(0.3 + len(chunk) * 0.01, 1.2))
                else:
                    await asyncio.sleep(settings.reply_min_interval_s)
                segs: list[Segment] = []
                if is_group and is_first and chunk and msg.msg_id:
                    segs.append(Segment(type=SegmentType.REPLY, data={"id": msg.msg_id}))
                segs.append(text_segment(chunk))
                if adapter:
                    await adapter.send(msg.channel, segs)
                    await self.bus.emit(EVENT_MESSAGE_SENT, {"channel": msg.channel.key(), "text": chunk})
                sent_any = True

        async def on_part(text: str) -> None:
            """人话化推送：短句攒到 80 字或 2 段再发，降低消息频率。"""
            text = text.strip()
            if not text:
                return
            parts.append(text)
            send_buf.append(text)
            if sum(len(t) for t in send_buf) >= 80 or len(send_buf) >= 2:
                await flush_send()

        result = await self._generate_reply(msg, person, on_part=on_part)
        result.latency_ms = int((time.time() - t0) * 1000)
        # 流结束：flush 剩余未发的短句
        await flush_send()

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
            # 群聊被 @ 或引用机器人触发：按回复内容选情绪表情贴标（QQ 快速表情回应，非发送）
            if is_group and msg.msg_id and (msg.mentioned or (quoted and quoted.get("is_bot"))):
                adapter = self.adapters.get(msg.platform)
                if adapter and hasattr(adapter, "add_emoji_like") and reply_text:
                    try:
                        await adapter.add_emoji_like(msg.msg_id, self._emoji_for_text(reply_text))
                    except Exception:
                        log.warning("表情贴标失败", exc_info=True)

        await self.bus.emit(
            EVENT_AGENT_FINISHED,
            {
                "channel": msg.channel.key(),
                "latency_ms": result.latency_ms,
                "tool_calls": result.tool_calls,
            },
        )
        log.info("回复完成 [%sms, tools=%d]: %s", result.latency_ms, result.tool_calls, reply_text[:60])
        asyncio.create_task(self._maybe_compact(msg.channel.key()))

    async def _rate_limited(self, channel_key: str) -> bool:
        """限流检查：冷却间隔 + 每分钟上限（0=不限）。防刷 API 额度。"""
        now = time.time()
        if now - self._last_reply_ts.get(channel_key, 0.0) < settings.rate_cool_down_s:
            return True
        # 防无界增长：通道数超阈值时清掉已空的历史队列（key 不再累积）
        if len(self._reply_history) > 500:
            empty = [k for k, q in self._reply_history.items() if not q]
            for k in empty:
                self._reply_history.pop(k, None)
        hist = self._reply_history.setdefault(channel_key, deque())
        while hist and now - hist[0] >= settings.rate_window_s:
            hist.popleft()
        if settings.rate_limit_per_min > 0 and len(hist) >= settings.rate_limit_per_min:
            return True
        self._last_reply_ts[channel_key] = now
        hist.append(now)
        return False

    async def _generate_reply(self, msg: ChatMessage, person, on_part=None) -> AgentResult:
        """构建上下文并驱动 LLM（流式 + 工具循环）。

        on_part: 可选回调，成句后立即推送（人话化流式）；为 None 时仅累积返回。
        """
        # 1. 历史
        history = await self._load_history(msg.channel.key())
        messages: list[dict] = [{"role": t.role, "content": t.content} for t in history]
        content: str | list = msg.raw_text or "…"
        if msg.trigger == "poke":
            content = f"{content}（你被戳了一下，用一句简短、自然、符合性格的话回应）"
        quoted = self._quoted.get(msg.msg_id)
        if quoted and quoted.get("is_bot") and quoted.get("text"):
            content = f"[引用了你的消息：「{quoted['text'][:120]}」]\n{content}"
        # 图片视觉：开启且消息带可访问图片时，转为多模态内容（LLM 原生看图）
        image_url = self._first_image_url(msg)
        if settings.image_vision and image_url and not self.llm.mock and msg.trigger != "poke":
            content = [
                {"type": "text", "text": str(content)},
                {"type": "image_url", "image_url": {"url": image_url}},
            ]
        messages.append({"role": "user", "content": content})


        # 2. 大上下文历史摘要 + 记忆检索（本人 + 全局）
        compacted = await self._get_compacted(msg.channel.key())
        hist_ctx = ""
        if compacted:
            hist_ctx = f"——历史摘要——\n{compacted.get('summary', '')}\n"
            key_msgs = compacted.get("key_messages") or []
            if key_msgs:
                hist_ctx += "重要的话：\n" + "\n".join(f"- 「{m}」" for m in key_msgs)
        recalls = await self.recall_svc.recall(
            MemoryRecall(
                query=msg.raw_text, person_id=person.id, limit=settings.memory_recall_k
            )
        )
        global_recalls = await self.recall_svc.recall(
            MemoryRecall(query=msg.raw_text, person_id="global", limit=3)
        )
        mem_lines = [f"- {e.content}" for e in recalls + global_recalls]
        profile_ctx = ""
        if person.id != "global":
            try:
                profile_row = await self.db.query_one(
                    "SELECT summary, generated_at FROM person_profiles WHERE person_id=?",
                    (person.id,),
                )
                if profile_row and profile_row.get("summary"):
                    gen = datetime.fromtimestamp(profile_row["generated_at"]).strftime("%m-%d")
                    profile_ctx = f"——{person.name}的画像（{gen} 更新）——\n{profile_row['summary']}\n"
            except Exception:
                pass
        memory_context = profile_ctx + hist_ctx + (("\n" + "\n".join(mem_lines)) if mem_lines else "")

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
            """累积文本；有 on_part 时按语义单元（句/段）即时推送。

            切分点：句末标点或空行（\\n\\n）。单换行不切（避免动作描述行被
            单独切出刷屏）；括号未闭合时整段暂不切，动作/补语与主句同单元。
            """
            nonlocal pending
            all_content.append(chunk)
            if on_part is None:
                return
            pending += chunk
            while True:
                m = re.search(r"[。！？!?；;~…]|\n{2,}", pending)
                if not m:
                    break
                candidate = pending[: m.end()]
                if candidate.count("（") > candidate.count("）"):
                    break  # 括号未闭合：动作/补语与主句同语义单元，等后续累积
                if len(candidate) < 8:
                    break
                sentence = candidate
                pending = pending[m.end():]
                if sentence.strip():
                    flushed.append(sentence)
                    await on_part(sentence)

        tool_calls_total = 0
        for _ in range(settings.agent_tool_rounds):
            round_msgs = [sys_msg] + messages
            round_content: list[str] = []
            round_tools: list[dict] = []
            if tools:
                # 有工具：内容先攒着，等本轮结束确认无工具调用再推流
                stream = self.llm.stream_chat_with_tools(
                    round_msgs, tools, model=settings.llm_think_model,
                    temperature=settings.llm_temperature,
                )
                async for event, payload in stream:
                    if event == "content":
                        round_content.append(payload)
                    elif event == "tool_calls":
                        round_tools = payload
            else:
                # 无工具：流式直通，成句即推
                stream = self.llm.stream_chat(round_msgs, model=settings.llm_chat_model, temperature=settings.llm_temperature)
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
                    tool_result = await self._exec_tool(tc["name"], tc["arguments"], msg)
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

    @staticmethod
    def _first_image_url(msg: ChatMessage) -> str:
        """取消息中第一张可用的图片地址（url 优先，退化为 file 字段）。"""
        for seg in msg.segments:
            if seg.type == SegmentType.IMAGE:
                url = seg.data.get("url") or seg.data.get("file") or ""
                if url:
                    return url
        return ""

    async def _exec_tool(self, name: str, arguments_json: str, msg: ChatMessage | None = None) -> str:
        try:
            args = json.loads(arguments_json or "{}")
        except json.JSONDecodeError:
            args = {}
        log.info("工具调用: %s %s", name, arguments_json[:120])
        # 审批闸门：沙箱默认敏感，插件工具按 sensitive 标记
        if name == "sandbox_exec" and self.sandbox.available:
            sensitive = settings.sandbox_requires_approval
        else:
            sensitive = self.plugins.is_sensitive(name)
        if sensitive and msg is not None:
            return await self.approval.request(
                name, args, msg.channel, msg.sender_id, msg.sender_name
            )
        if name == "sandbox_exec" and self.sandbox.available:
            return await self.sandbox.invoke(args.get("code", ""))
        return await self.plugins.invoke_tool(name, arguments_json)

    async def _get_compacted(self, channel_key: str) -> dict | None:
        raw = await self.db.kv_get(f"{_COMPACT_UPTO_PREFIX}{channel_key}")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    async def _maybe_compact(self, channel_key: str) -> None:
        """异步压缩：历史超过阈值时把最旧批次总结为摘要（多级），原文归档保留不删除。"""
        lock = self._compact_locks.setdefault(channel_key, asyncio.Lock())
        async with lock:
            count = await self.db.query_one(
                "SELECT COUNT(*) AS c FROM messages WHERE channel_key=? AND archived=0",
                (channel_key,),
            )
            if not count or count["c"] <= settings.history_compaction_threshold:
                return
            if self.llm.mock:
                return  # mock 模式不产生垃圾摘要
            rows = await self.db.query(
                "SELECT id, role, content, ts FROM messages WHERE channel_key=? AND archived=0 "
                "ORDER BY ts ASC LIMIT ?",
                (channel_key, settings.history_compaction_batch),
            )
            if not rows:
                return
            old = await self._get_compacted(channel_key)
            excerpt = f"（之前的摘要）{old['summary']}\n" if old else ""
            raw = await self.llm.chat(
                [{"role": "user", "content": COMPACTION_PROMPT.format(messages=excerpt[:6000])}],
                model=settings.llm_think_model,
                temperature=settings.llm_temperature,
            )
            summary, key_msgs = self._parse_compaction(raw)
            if not summary:
                log.warning("压缩总结为空，保留原始消息稍后重试")
                return
            await self.db.kv_set(
                f"{_COMPACT_UPTO_PREFIX}{channel_key}",
                json.dumps({"summary": summary, "key_messages": key_msgs}, ensure_ascii=False),
            )
            # 归档已压缩消息而非删除：原文不可变保留，摘要可回溯（借鉴 max 的不可变账本设计）
            # 用 id 精确匹配（ts 可能同秒重复，ts IN 会把未进摘要的同 ts 消息一并归档）
            batch_ids = [r["id"] for r in rows]
            placeholders = ",".join("?" for _ in batch_ids)
            await self.db.execute(
                f"UPDATE messages SET archived=1 WHERE channel_key=? AND id IN ({placeholders})",
                (channel_key, *batch_ids),
            )
            log.info("已压缩并归档 %s 条历史（摘要 %s 字，关键原话 %s 句）", len(rows), len(summary), len(key_msgs))
        # 摘要落记忆：私聊通道按绑定归属 person，群聊不落（跨人内容防泄露），
        # 使压缩历史可被向量检索 / 画像聚合，不再只存在于 kv 摘要
        try:
            await self._persist_compaction_memory(channel_key, summary, key_msgs)
        except Exception:
            log.warning("压缩摘要落记忆失败（不影响压缩）: %s", channel_key, exc_info=True)

    async def _persist_compaction_memory(self, channel_key: str, summary: str, key_msgs: list[str]) -> None:
        """把压缩摘要落为一条 SEMANTIC 记忆（source_type=compaction）。"""
        parts = channel_key.split(":")
        if len(parts) < 3 or parts[1] != "private":
            return  # 群聊摘要跨说话人，不落记忆（避免泄露给其他人物召回）
        row = await self.db.query_one(
            "SELECT person_id FROM bindings WHERE platform=? AND external_id=?",
            (parts[0], parts[2]),
        )
        if not row:
            return  # 私聊账号尚未绑定 person，跳过（后续固化仍可摄取原文）
        content = summary
        if key_msgs:
            content += "\n重要的话：\n" + "\n".join(f"- 「{m}」" for m in key_msgs)
        # 同一通道的旧压缩摘要标记 superseded（版本链新代旧）
        old_rows = await self.db.query(
            "SELECT id FROM memories WHERE source_type='compaction' AND source_channel=?"
            " AND status='active' ORDER BY created_at DESC",
            (channel_key,),
        )
        supersedes_id = ""
        if old_rows:
            ids = [r["id"] for r in old_rows]
            placeholders = ",".join("?" for _ in ids)
            await self.db.execute(
                f"UPDATE memories SET status='superseded' WHERE id IN ({placeholders})",
                tuple(ids),
            )
            supersedes_id = ids[0]
        entry = MemoryEntry(
            person_id=row["person_id"],
            kind=MemoryKind.SEMANTIC,
            importance=0.6,
            tags=["compacted"],
            source_type="compaction",
            source_channel=channel_key,
            content=content[:4000],
            confidence=0.7,
            supersedes_id=supersedes_id,
        )
        await self.memory_store.add(entry)

    def _parse_compaction(self, raw: str) -> tuple[str, list[str]]:
        """解析压缩结果 JSON（容忍 markdown 代码围栏与多余文本）。"""
        text = raw.strip()
        if text.startswith("```"):
            rest = text[3:]
            if "```" in rest:
                text = rest.split("```", 1)[0]
            if text.startswith("json"):
                text = text[4:].strip()
        summary, key_msgs = "", []
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                summary = str(data.get("summary", "")).strip()
                key_msgs = [
                    str(m).strip()
                    for m in (data.get("key_messages") or [])
                    if str(m).strip()
                ][:5]
        except (json.JSONDecodeError, AttributeError):
            pass
        if not summary and raw.strip():
            summary = raw.strip()
        return summary[: settings.history_summary_max_chars], key_msgs

    async def _on_approval_decided(self, payload: dict) -> None:
        """审批通过后主动告知来源会话并自动执行工具。"""
        if payload.get("status") != "approved":
            return
        tool_name = payload.get("tool_name")
        channel_key = payload.get("channel_key")
        args = payload.get("args") or {}
        if not channel_key or not tool_name:
            return
        try:
            platform_s, ctype_s, cid = channel_key.split(":")
            channel = ChatChannel(
                platform=Platform(platform_s),
                channel_type=ChannelType(ctype_s),
                channel_id=cid,
            )
        except ValueError:
            return
        adapter = self.adapters.get(channel.platform)
        if not adapter:
            return
        try:
            if tool_name == "sandbox_exec" and self.sandbox.available:
                result = await self.sandbox.invoke(args.get("code", ""))
            else:
                result = await self.plugins.invoke_tool(
                    tool_name, json.dumps(args, ensure_ascii=False)
                )
            text = f"主人批准了，我来帮你执行：\n{result}"
        except Exception as exc:
            text = f"主人批准了，但我执行失败了：{exc}"
        await adapter.send(channel, [text_segment(text)])

    # ---------------------------------------------------------------- 工具函数

    @staticmethod
    def _emoji_for_text(text: str) -> int:
        """按回复文本基调映射 QQ 表情 id（set_msg_emoji_like 用，动态选）。"""
        if any(w in text for w in ("哈哈", "开心", "好耶", "嘿嘿", "喜欢", "爱", "太好了")):
            return 13   # 呲牙
        if any(w in text for w in ("生气", "气死", "讨厌", "恼", "火大")):
            return 11   # 发怒
        if any(w in text for w in ("难过", "伤心", "哭", "失落", "委屈", "唉")):
            return 15   # 难过
        if any(w in text for w in ("哇", "惊", "天哪", "竟然", "没想到")):
            return 0    # 惊讶
        return 14       # 微笑（默认）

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
            return await self._private_allowed(msg)
        if msg.platform == Platform.CONSOLE:
            return True
        # 群级开关：白名单（空=全允许）与黑名单（优先）
        gid = msg.channel.channel_id
        if settings.group_block and gid in [g.strip() for g in settings.group_block.split(",") if g.strip()]:
            return False
        if settings.group_allow and gid not in [g.strip() for g in settings.group_allow.split(",") if g.strip()]:
            return False
        # 群聊触发条件：被 @（adapter 剥离 @ 段去噪后打 mentioned 标记）/ 引用机器人 / 提到人设名
        if msg.mentioned:
            return True
        if await self._is_reply_to_bot(msg):
            return True
        self_id = await self._get_self_id(msg.platform)
        for seg in msg.segments:
            if seg.type == SegmentType.AT and self_id and str(seg.data.get("qq", "")) == self_id:
                return True
        name = self.persona.get().name
        # 短名字（如单字「心」）不做子串匹配：否则「开心」「中心」等群消息全触发，
        # 违背「群聊避免打扰」的设计意图；此类人设只靠 @ / 引用触发
        if name and len(name) >= 2 and name in msg.raw_text:
            return True
        return False

    async def _private_allowed(self, msg: ChatMessage) -> bool:
        """私聊策略：all 全部回复 / owner 仅主人 / none 私聊不回复。"""
        policy = (settings.private_policy or "all").strip().lower()
        if policy == "none":
            return False
        if policy == "owner":
            row = await self.db.query_one(
                "SELECT is_owner FROM bindings WHERE platform=? AND external_id=?",
                (msg.platform.value, msg.sender_id),
            )
            if row and row["is_owner"]:
                return True
            owner_platform, _, owner_ext = settings.owner_binding.partition(":")
            return bool(settings.owner_binding and owner_platform == msg.platform.value and owner_ext == msg.sender_id)
        return True

    async def _get_self_id(self, platform: Platform) -> str:
        """查询并缓存平台侧机器人自身 id。"""
        self_id = self._self_ids.get(platform.value)
        if self_id:
            return self_id
        adapter = self.adapters.get(platform)
        if adapter:
            try:
                profile = await adapter.get_profile()
                self_id = profile.bot_id or ""
                self._self_ids[platform.value] = self_id
            except Exception:
                return ""
        return self_id or ""

    async def _is_reply_to_bot(self, msg: ChatMessage) -> bool:
        """群消息带 reply 段且引用的正是机器人发的消息 → 视为触发。"""
        reply_seg = next((s for s in msg.segments if s.type == SegmentType.REPLY), None)
        quoted_id = (reply_seg.data.get("id", "") if reply_seg else "") or ""
        if not quoted_id or not msg.msg_id:
            return False
        quoted = self._quoted.get(msg.msg_id)
        if quoted is None:
            quoted = await self._fetch_quoted(msg, quoted_id)
            self._quoted[msg.msg_id] = quoted
        return bool(quoted and quoted.get("is_bot"))

    async def _fetch_quoted(self, msg: ChatMessage, quoted_id: str) -> dict | None:
        """查询被引用消息，标记其是否机器人所发（供触发判定与上下文注入）。"""
        adapter = self.adapters.get(msg.platform)
        if not adapter or not hasattr(adapter, "get_message"):
            return None
        try:
            info = await adapter.get_message(quoted_id)
        except Exception:
            return None
        if not info:
            return None
        self_id = await self._get_self_id(msg.platform)
        info["is_bot"] = bool(self_id and info.get("sender_id") == self_id)
        return info

    async def _save_history(self, msg: ChatMessage, role: str) -> None:
        # mock 模式回复是模板：落库会污染切回真实 LLM 后的上下文（PROGRESS #46）
        if role == "assistant" and self.llm.mock:
            return
        await self.db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name,"
            " segments_json, ts, platform_msg_id) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                msg.id,
                msg.channel.key(),
                role,
                msg.raw_text,
                msg.sender_id,
                msg.sender_name,
                dumps_json([s.model_dump() for s in msg.segments]),
                msg.timestamp,
                msg.msg_id,
            ),
        )

    async def _on_message_recalled(self, payload) -> None:
        """消息撤回：把对应历史标记归档，bot 不再引用已撤回内容。"""
        msg_id = payload.get("message_id") if isinstance(payload, dict) else None
        if not msg_id:
            return
        try:
            await self.db.execute(
                "UPDATE messages SET archived=1 WHERE platform_msg_id=? AND archived=0",
                (str(msg_id),),
            )
            log.info("消息已撤回并归档: %s", msg_id)
        except Exception:
            log.warning("撤回处理失败: %s", msg_id, exc_info=True)

    async def _record_channel(self, channel: ChatChannel) -> None:
        await self.db.execute(
            "INSERT INTO channels(key, platform, channel_type, channel_id, last_active) "
            "VALUES(?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET last_active=excluded.last_active",
            (channel.key(), channel.platform.value, channel.channel_type.value, channel.channel_id, time.time()),
        )


    async def _load_history(self, channel_key: str) -> list[AgentTurn]:
        rows = await self.db.query(
            "SELECT role, content, ts FROM messages WHERE channel_key=? AND role IN ('user','assistant') AND archived=0 "
            "ORDER BY ts DESC LIMIT ?",
            (channel_key, settings.history_turns * 2),
        )
        turns = [AgentTurn(role=r["role"], content=r["content"] or "", ts=r["ts"]) for r in rows]
        turns.reverse()
        return turns
