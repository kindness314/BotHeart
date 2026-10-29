"""Agent 编排器 — BotHeart 的大脑。

流程：
  消息 → 身份解析 → 插件快速通道 → 上下文构建（人设+情感+记忆+历史）
  → LLM（流式 + 工具循环）→ 人话化拆条发送 → 历史落库 → 记忆摄取（异步）
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections import deque
from datetime import datetime

from botheart.agent.persona import format_growth_section
from botheart.agent.prompts import COMPACTION_PROMPT, INITIATOR_PROMPT
from botheart.agent.types import AgentResult, AgentTurn
from botheart.config import settings
from botheart.core.bus import (
    EVENT_ADAPTER_CONNECTED,
    EVENT_ADAPTER_DISCONNECTED,
    EVENT_AGENT_FINISHED,
    EVENT_AGENT_STARTED,
    EVENT_APPROVAL_DECIDED,
    EVENT_APPROVAL_REQUESTED,
    EVENT_MESSAGE_RECEIVED,
    EVENT_MESSAGE_RECALLED,
    EVENT_MESSAGE_SENT,
    EVENT_QQ_REQUEST,
    EventBus,
)
from botheart.core.db import DB, dumps_json
from botheart.core.llm import LLMClient
from botheart.core.vision import describe_image
from botheart.guardrails import GuardrailBlocked, get_guardrails
from botheart.memory.experience import PLATFORM_ID_MATCH, ExperienceStore
from botheart.schemas.growth import GrowthContext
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

# 工具返回值里代表“没有成功执行”的固定前缀（插件加载器与沙箱管理器各自约定）
_TOOL_ERROR_PREFIXES = ("工具执行出错：", "未知工具：", "工具参数必须是 JSON 对象")
_SANDBOX_FAILED_PREFIX = "执行失败"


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
        experience: ExperienceStore | None = None,
        growth=None,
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
        self.experience = experience or ExperienceStore(db)
        # 成长联动（撤回/删除使失效证据对应的条目显式退役）；可为空（测试/精简装配）
        self.growth = growth
        self._growth_missing_warned = False  # 未装配只提示一次，避免每轮刷屏
        self._self_ids: dict[str, str] = {}  # platform -> bot id
        self._started = False
        self._quoted: dict[str, dict] = {}  # msg_id -> 引用消息信息（含 is_bot），防重复查询
        self._compact_locks: dict[str, asyncio.Lock] = {}
        self._channel_locks: dict[str, asyncio.Lock] = {}  # 同通道串行处理，防并发回复错乱
        self._last_reply_ts: dict[str, float] = {}  # 通道 -> 最近回复时间（冷却限流）
        self._reply_history: dict[str, "collections.deque"] = {}  # 通道 -> 最近回复时间戳（分钟限流）
        self._disconnected_at: dict[str, float] = {}  # platform -> 最近一次断开时间（掉线恢复窗口起点）
        self._recovery_task: asyncio.Task | None = None  # 掉线恢复单飞
    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.bus.subscribe(EVENT_MESSAGE_RECEIVED, self.handle_message)
        self.bus.subscribe(EVENT_APPROVAL_DECIDED, self._on_approval_decided)
        self.bus.subscribe(EVENT_APPROVAL_REQUESTED, self._on_approval_requested)
        self.bus.subscribe(EVENT_MESSAGE_RECALLED, self._on_message_recalled)
        self.bus.subscribe(EVENT_QQ_REQUEST, self._on_qq_request)
        self.bus.subscribe(EVENT_ADAPTER_CONNECTED, self._on_adapter_connected)
        self.bus.subscribe(EVENT_ADAPTER_DISCONNECTED, self._on_adapter_disconnected)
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
            # 入站即落库（含不触发回复的群消息与被限流跳过的消息）：
            # 会话记录/压缩/恢复都以 messages 表为准，漏存会导致面板显示不全、上下文残缺。
            # _save_history 按 platform_msg_id 去重，_reply_inner 不再重复保存 user 消息。
            inserted = await self._save_history(msg, "user")
            if msg.msg_id and not inserted:
                return  # 平台重推同一入站，不再执行插件、看图、召回或 LLM

            # 会话级权限闸门：QQ 管理页可按会话放行/禁用。
            # 消息已落库（上面），但被禁会话 bot 永不回复；默认禁止——kv 无记录即视为禁用。
            if msg.platform == Platform.QQ:
                key = f"qq:{msg.channel.channel_type.value}:{msg.channel.channel_id}"
                if (await self.db.kv_get(key)) != "0":
                    return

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
        except GuardrailBlocked as exc:
            log.info("处理消息已暂停：%s", exc)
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
        # 与真实入站一致：测试台会话也登记通道，否则 /api/channels 看不到这次对话
        await self._record_channel(msg.channel)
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

    async def proactive_message(self, person, channel: ChatChannel) -> bool:
        """主动对话：由 Initiator 调度调用。"""
        adapter = self.adapters.get(channel.platform)
        if adapter is None:
            return False
        if channel.platform == Platform.QQ and await self.db.kv_get(channel.key()) != "0":
            return False
        if not await self._private_allowed(ChatMessage(
            platform=channel.platform, channel=channel,
            sender_id=channel.channel_id, sender_name=person.name,
        )):
            return False
        card = self.persona.get()
        emo = self.emotion.get_state()
        recalls = await self.recall_svc.recall(
            MemoryRecall(query=f"最近和{person.name}的聊天", person_id=person.id, limit=3)
        )
        mem = "\n".join(f"- {e.content}" for e in recalls) or "（还没有太多关于 TA 的记忆）"
        prompt = INITIATOR_PROMPT.format(
            bot_name=card.name, person_name=person.name, memory=mem
        )
        # 主动消息与普通回复同一口径：同一上下文的 active trait，同一段措辞
        growth_context = await self._growth_context(channel.key(), person.id)
        system = card.speech_style
        if growth_context:
            system = f"{system}\n\n{format_growth_section(growth_context)}".strip()
        text = await self.llm.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            model=settings.llm_chat_model,
            temperature=settings.llm_temperature,
        )
        text = (text or "").strip()
        if not text:
            return False
        try:
            resp = await adapter.send(channel, [text_segment(text)])
        except Exception as exc:
            log.warning("主动消息发送失败: %s", channel.key(), exc_info=True)
            await self._log_action(
                source_key=f"send:proactive:{channel.key()}:{int(time.time() * 1000)}",
                name="send_message",
                outcome="failed",
                detail=f"{type(exc).__name__}: {exc}",
                channel_key=channel.key(),
            )
            return False
        await self.bus.emit(EVENT_MESSAGE_SENT, {"channel": channel.key(), "text": text})
        # 落库为 assistant 历史：用户回复时上下文里有 bot 的主动问候（连贯性）
        # 平台消息 id 用于撤回时让这条 self 经历失效；适配器没返回就留空，不假填
        await self._save_history(
            ChatMessage(
                platform=channel.platform,
                channel=channel,
                sender_id=person.id,
                sender_name=person.name,
                raw_text=text,
                is_self=True,
                msg_id=getattr(resp, "group_msg_id", "") or "",
            ),
            "assistant",
        )
        return True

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

        sent_platform_ids: list[str] = []  # 实际发出的平台消息 id：撤回时据此让 self 经历失效
        sent_chunks: list[str] = []  # 实际发出的文本：生成但没发出去的不算“说过”

        async def flush_send() -> None:
            """合并缓冲发送：群聊首条带引用；超长按 reply_split_len 切分。

            只有适配器确认发送的片段才进入历史/经历；失败时保留已发出的部分，
            并把这次发送失败登记为行动结局。
            """
            nonlocal sent_any
            if not send_buf:
                return
            text = "".join(send_buf)
            send_buf.clear()
            chunks = self._split_reply(text) if len(text) > settings.reply_split_len else [text]
            adapter = self.adapters.get(msg.platform)
            if adapter is None:
                await self._log_action(
                    source_key=f"send:{msg.id}",
                    name="send_message",
                    outcome="failed",
                    detail="没有可用的平台适配器，回复未发送",
                    msg=msg,
                )
                return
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
                try:
                    resp = await adapter.send(msg.channel, segs)
                except Exception as exc:
                    log.warning("发送失败: %s", msg.channel.key(), exc_info=True)
                    await self._log_action(
                        source_key=f"send:{msg.id}",
                        name="send_message",
                        outcome="failed",
                        detail=f"{type(exc).__name__}: {exc}",
                        msg=msg,
                    )
                    return  # 已发出的片段保留在 sent_chunks，后续不再发送
                # 适配器没返回 id 时留空，不假填：这类 self 经历无法被平台撤回撤证
                platform_id = getattr(resp, "group_msg_id", "") if resp is not None else ""
                if platform_id:
                    sent_platform_ids.append(str(platform_id))
                sent_chunks.append(chunk)
                sent_any = True
                await self.bus.emit(EVENT_MESSAGE_SENT, {"channel": msg.channel.key(), "text": chunk})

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
        # user 消息已在 _handle_message_locked 入站时落库（platform_msg_id 去重），这里只存 assistant 回复。
        # 存实际发出的文本：生成但没发出去的内容不能当成“心说过的”，部分发送只保留已发部分。
        sent_text = "".join(sent_chunks)
        reply_text = sent_text or "".join(parts)
        if sent_text:
            await self._save_history(
                ChatMessage(
                    platform=msg.platform,
                    channel=msg.channel,
                    sender_id=msg.sender_id,
                    sender_name=msg.sender_name,
                    raw_text=sent_text,
                    is_self=True,
                    # 拆条回复的多个平台 id 逗号分隔：撤回任一条都能让该来源失效
                    msg_id=",".join(sent_platform_ids),
                ),
                "assistant",
            )
            await self.emotion.observe(sent_text, is_user=False)
            # 群聊被 @ 或引用机器人触发：按回复内容选情绪表情贴标（QQ 快速表情回应，非发送）
            if is_group and msg.msg_id and (msg.mentioned or (quoted and quoted.get("is_bot"))):
                adapter = self.adapters.get(msg.platform)
                if adapter and hasattr(adapter, "add_emoji_like") and sent_text:
                    try:
                        await adapter.add_emoji_like(msg.msg_id, self._emoji_for_text(sent_text))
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
        asyncio.create_task(self._safe_compact(msg.channel.key()))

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
        """门禁触发后立即结束当前轮，不重试或切换模型。"""
        try:
            return await self._generate_reply_inner(msg, person, on_part)
        except GuardrailBlocked as exc:
            text = f"对外 API 请求已暂停：{exc}。请在管理面板的禁令页处理。"
            log.info("对话已暂停：%s", exc)
            if on_part is not None:
                await on_part(text)
            result = AgentResult(text=text, model=settings.llm_chat_model)
            result.parts = [text]
            return result

    async def _growth_context(self, channel_key: str, person_id: str) -> str:
        """本上下文可注入的成长段正文；未装配或读取失败时为空（不阻断回复）。

        与 `select` 同口径：只取该 (channel_key, person_id) 仍有效证据的 active
        trait；candidate/retired、其他人、群聊互不串。读取失败只记日志。
        运行时开关 `settings.growth_enabled` 关闭时直接短路（不查库、不注入）。
        未装配时只提示一次：接线回归不应静默，也不该每轮刷屏。用手工构造
        （`object.__new__`、未跑 __init__）的实例也安全：缺少 `growth` 属性按未装配处理。
        """
        if not settings.growth_enabled:
            return ""  # 用户停用成长：不注入，也不当作"未装配"告警
        growth = getattr(self, "growth", None)
        if growth is None:
            if not getattr(self, "_growth_missing_warned", False):
                self._growth_missing_warned = True
                log.warning("成长服务未装配：对话不会注入成长倾向（后续轮次不再提示）")
            return ""
        try:
            return await growth.select_context(
                GrowthContext(person_id=person_id or "", channel_key=channel_key)
            )
        except Exception:
            log.warning("成长倾向读取失败，本轮不注入: %s", channel_key, exc_info=True)
            return ""

    async def _generate_reply_inner(self, msg: ChatMessage, person, on_part=None) -> AgentResult:
        """构建上下文并驱动 LLM（流式 + 工具循环）。

        on_part: 可选回调，成句后立即推送（人话化流式）；为 None 时仅累积返回。
        """
        # 1. 历史
        history = await self._load_history(msg.channel.key())
        is_group = msg.channel.channel_type == ChannelType.GROUP
        messages: list[dict] = []
        for t in history:
            hcontent = t.content
            # 群聊：历史消息带说话人名字，LLM 才能分清谁说的（私聊单人不加，省 token）
            if is_group and t.role == "user" and t.sender_name:
                hcontent = f"【{t.sender_name}】{hcontent}"
            messages.append({"role": t.role, "content": hcontent})
        content: str | list = msg.raw_text or "…"
        # 当前消息同样带名字（群聊）：否则 LLM 知道历史谁说的，不知道这句谁说的
        if is_group and msg.sender_name:
            content = f"【{msg.sender_name}】{content}"
        if msg.trigger == "poke":
            content = f"{content}（你被戳了一下，用一句简短、自然、符合性格的话回应）"
        quoted = self._quoted.get(msg.msg_id)
        if quoted and quoted.get("is_bot") and quoted.get("text"):
            content = f"[引用了你的消息：「{quoted['text'][:120]}」]\n{content}"
        # 图片理解：视觉模型描述（配置 vision_model 时）或 NapCat OCR 兜底。
        # 描述写回 raw_text：随历史落库，后续轮次仍能引用图片内容（QQ 图链会过期）
        image_url = self._first_image_url(msg)
        if image_url and not self.llm.mock and msg.trigger != "poke":
            desc = await self._look_image(msg.platform, image_url)
            if desc:
                content = f"{content}\n（图片内容：{desc}）"
                msg.raw_text = f"{msg.raw_text}（图片内容：{desc}）"
        messages.append({"role": "user", "content": content})


        # 2. 大上下文历史摘要 + 记忆检索（本人 + 全局）
        compacted = await self._get_compacted(msg.channel.key())
        hist_ctx = ""
        if compacted:
            hist_ctx = f"——历史摘要——\n{compacted.get('summary', '')}\n"
            key_msgs = compacted.get("key_messages") or []
            if key_msgs:
                hist_ctx += "重要的话：\n" + "\n".join(f"- 「{m}」" for m in key_msgs)
        query_embedding = await self.recall_svc.embed_query(msg.raw_text)
        touched_ids: set[str] = set()
        recalls = await self.recall_svc.recall(
            MemoryRecall(
                query=msg.raw_text, person_id=person.id, limit=settings.memory_recall_k
            ), query_embedding=query_embedding, touched_ids=touched_ids,
        )
        global_recalls = await self.recall_svc.recall(
            MemoryRecall(query=msg.raw_text, person_id="global", limit=3),
            query_embedding=query_embedding, touched_ids=touched_ids,
        )
        unique_recalls = {e.id: e for e in recalls + global_recalls}
        mem_lines = [f"- {e.content}" for e in unique_recalls.values()]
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
        growth_context = await self._growth_context(msg.channel.key(), person.id)
        system = self.persona.build_system_prompt(
            card, emo, now_str, memory_context, growth_context=growth_context
        )
        sys_msg = {"role": "system", "content": system}

        # 4. 工具
        tools: list[dict] = []
        tools += self.plugins.get_tools()
        if self.sandbox.available:
            tools.extend(self.sandbox.as_tools())
        if tools:
            # 工具纪律:人格系统提示只讲人设不讲工具,模型会在完整上下文里口头声称
            # 「已执行」而不真调工具(2026-10-06 实测两次);须显式禁止
            system += (
                "\n\n## 工具\n需要计算、画图、执行代码或查询时,直接调用对应工具完成;"
                "禁止在未真正调用工具的情况下声称已经完成该动作。"
            )
            sys_msg = {"role": "system", "content": system}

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
        search_results: dict[str, str] = {}  # 仅复用本次回复内相同搜索，不影响有状态工具
        # 工具轮模型：工具常驻后工具轮即主对话路径，统一走聊天模型（think 模型会让
        # 每条闲聊都付出推理延迟；沙箱代码出错可靠工具轮自纠正，不需要强模型）
        tool_model = settings.llm_chat_model
        for _ in range(settings.agent_tool_rounds):
            round_msgs = [sys_msg] + messages
            round_tools: list[dict] = []
            if tools:
                # 有工具：同样增量推流（「我算算」这类前置语直接发出，像真人）；
                # 内容与工具调用同轮出现时以工具调用为准（内容已推不回收，罕见）
                stream = self.llm.stream_chat_with_tools(
                    round_msgs, tools, model=tool_model,
                    temperature=settings.llm_temperature,
                    session_id=msg.channel.key(),
                )
                async for event, payload in stream:
                    if event == "content":
                        await feed(payload)
                    elif event == "tool_calls":
                        round_tools = payload
            else:
                # 无工具：流式直通，成句即推
                stream = self.llm.stream_chat(round_msgs, model=settings.llm_chat_model, temperature=settings.llm_temperature, session_id=msg.channel.key())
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
                    search_key = ""
                    if tc["name"] == "web_search":
                        try:
                            search_args = json.loads(tc["arguments"] or "{}")
                            if isinstance(search_args, dict):
                                search_key = json.dumps(search_args, sort_keys=True, ensure_ascii=False)
                        except (json.JSONDecodeError, TypeError):
                            pass
                    if search_key and search_key in search_results:
                        tool_result = search_results[search_key]
                    else:
                        tool_result = await self._exec_tool(
                            tc["name"], tc["arguments"], msg, tc.get("id", "")
                        )
                        if search_key:
                            search_results[search_key] = tool_result
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": tool_result})
                continue  # 执行工具后重入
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

    async def _look_image(self, platform: Platform, image_url: str) -> str:
        """看图：视觉模型描述优先；未配置时 NapCat OCR 兜底（只识别图中文字）。"""
        desc = await describe_image(image_url)
        if desc:
            return desc
        adapter = self.adapters.get(platform)
        ocr = getattr(adapter, "ocr_image", None)
        if ocr is None:
            return ""
        text = await ocr(image_url)
        return f"图中文字：{text}" if text else ""

    def _sandbox_capability_error(self, name: str) -> str:
        if not self.sandbox.available:
            return "沙箱不可用，执行已拒绝"
        if name == "sandbox_shell" and not self.sandbox.network_enabled:
            return "Docker 无网后端不支持 Shell，执行已拒绝"
        return ""

    # ---- 行动经历 ----
    @staticmethod
    def _action_source_key(
        name: str, arguments_json: str, msg: ChatMessage | None, call_id: str
    ) -> str:
        """同一调用的稳定来源键：有 tool_call id 用它，否则按工具名+参数指纹。"""
        scope = msg.id if msg is not None else ""
        if call_id:
            return f"tool:{scope}:{call_id}"
        digest = hashlib.sha1(f"{name}\x00{arguments_json}".encode()).hexdigest()[:16]
        return f"tool:{scope}:{name}:{digest}"

    @staticmethod
    def _tool_outcome(text: str) -> str:
        """按工具返回值判定真实结局：插件错误前缀与沙箱失败前缀都算 failed。"""
        if text.startswith(_TOOL_ERROR_PREFIXES) or text.startswith(_SANDBOX_FAILED_PREFIX):
            return "failed"
        return "succeeded"

    async def _log_action(
        self,
        *,
        source_key: str,
        name: str,
        outcome: str,
        detail: str,
        msg: ChatMessage | None = None,
        channel_key: str = "",
    ) -> None:
        """把真实发生的行动结局写入经历账本；登记失败只记日志，绝不打断回复。"""
        channel_key = channel_key or (msg.channel.key() if msg is not None else "")
        if not source_key or not channel_key:
            return
        try:
            episode_id = await self.experience.episode_at(
                channel_key, msg.timestamp if msg is not None else time.time()
            )
            await self.experience.record_action(
                source_key=source_key,
                context=GrowthContext(person_id="", channel_key=channel_key),
                episode_id=episode_id,
                name=name,
                outcome=outcome,
                content=detail,
                source_message_ids=[msg.id] if msg is not None and msg.id else [],
            )
        except Exception:
            log.warning("行动经历登记失败: %s", source_key, exc_info=True)

    async def _exec_tool(
        self, name: str, arguments_json: str, msg: ChatMessage | None = None, call_id: str = ""
    ) -> str:
        try:
            args = json.loads(arguments_json or "{}")
        except json.JSONDecodeError:
            args = {}
        log.info("工具调用: %s %s", name, arguments_json[:120])
        source_key = self._action_source_key(name, arguments_json, msg, call_id)

        async def record(outcome: str, detail: str) -> None:
            """只登记真实发生的结局：denied/failed/succeeded，待审批不登记。"""
            if msg is None:
                # 没有来源会话就没有可见范围：无法归属的行动不入账
                return
            await self._log_action(
                source_key=source_key,
                name=name,
                outcome=outcome,
                detail=f"{arguments_json} → {detail}",
                msg=msg,
            )

        # 沙箱名称保留：能力缺失时拒绝，不能转交同名插件绕过审批。
        is_sandbox = name in ("sandbox_exec", "sandbox_shell")
        if is_sandbox:
            capability_error = self._sandbox_capability_error(name)
            if capability_error:
                await record("denied", capability_error)
                return capability_error
            sensitive = settings.sandbox_requires_approval or (
                self.sandbox.network_enabled and settings.sandbox_net_requires_approval
            )
        else:
            sensitive = self.plugins.is_sensitive(name)
        if sensitive:
            if msg is None:
                return "敏感工具需要主人审批，缺少来源会话，执行已拒绝"
            # 待审批：操作尚未发生，不产生已完成行动；结局在审批决定后登记
            return await self.approval.request(
                name, args, msg.channel, msg.sender_id, msg.sender_name
            )
        if is_sandbox:
            try:
                if name == "sandbox_shell":
                    text, files = await self.sandbox.run_shell_with_files(args.get("commands", ""))
                else:
                    text, files = await self.sandbox.run_with_files(args.get("code", ""))
            except Exception as exc:
                await record("failed", f"{type(exc).__name__}: {exc}")
                raise
            if files and msg is not None:
                await self._send_sandbox_files(msg.channel, files)
            await record(self._tool_outcome(text), text)
            return text
        try:
            result = await self.plugins.invoke_tool(name, arguments_json, msg=msg)
        except GuardrailBlocked as exc:
            # 护栏拦截：请求没有发生，结局是 denied
            await record("denied", str(exc))
            raise
        await record(self._tool_outcome(result), result)
        return result

    async def _send_sandbox_files(self, channel: ChatChannel, files: list[dict]) -> None:
        """把沙箱产出文件发到来源会话:图片走图片段(NapCat 支持 base64),其余走文件上传。"""
        adapter = self.adapters.get(channel.platform)
        if adapter is None:
            return
        for f in files:
            try:
                if str(f.get("mime", "")).startswith("image/"):
                    await adapter.send(
                        channel,
                        [Segment(type=SegmentType.IMAGE, data={"file": f"base64://{f['b64']}"})],
                    )
                elif not await adapter.send_file(channel, f.get("name") or "file", f.get("b64") or ""):
                    log.info("沙箱文件无法发送(平台不支持),仅列名: %s", f.get("name"))
            except Exception:
                log.warning("沙箱文件发送失败: %s", f.get("name"), exc_info=True)

    async def _get_compacted(self, channel_key: str) -> dict | None:
        raw = await self.db.kv_get(f"{_COMPACT_UPTO_PREFIX}{channel_key}")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    async def _safe_compact(self, channel_key: str) -> None:
        """压缩任务兜底：LLM 失败只记日志，不留 Task exception was never retrieved。"""
        try:
            await self._maybe_compact(channel_key)
        except GuardrailBlocked as exc:
            log.info("历史压缩已暂停：%s", exc)
        except Exception:
            log.warning("历史压缩失败: %s", channel_key, exc_info=True)

    async def _maybe_compact(self, channel_key: str) -> None:
        """异步压缩：历史超过阈值时把最旧批次总结为摘要（多级），原文归档保留不删除。"""
        lock = self._compact_locks.setdefault(channel_key, asyncio.Lock())
        async with lock:
            count = await self.db.query_one(
                "SELECT COUNT(*) AS c FROM messages m WHERE channel_key=? AND archived=0 "
                "AND NOT EXISTS (SELECT 1 FROM compaction_attempt_sources s WHERE s.channel_key=m.channel_key AND s.message_id=m.id)",
                (channel_key,),
            )
            if not count or count["c"] <= settings.history_compaction_threshold:
                return
            if self.llm.mock:
                return  # mock 模式不产生垃圾摘要
            rows = await self.db.query(
                "SELECT id, role, content, ts FROM messages m WHERE channel_key=? AND archived=0 "
                "AND NOT EXISTS (SELECT 1 FROM compaction_attempt_sources s WHERE s.channel_key=m.channel_key AND s.message_id=m.id) "
                "ORDER BY ts ASC LIMIT ?",
                (channel_key, settings.history_compaction_batch),
            )
            if not rows:
                return
            old = await self._get_compacted(channel_key)
            excerpt = f"（之前的摘要）{old['summary']}\n" if old else ""
            included = []
            for row in rows:
                line = f"{row['role']}: {row['content']}"
                if included and len(excerpt) + len(line) + 1 > 6000:
                    break
                excerpt += line + "\n"
                included.append(row)
            rows = included
            prompt = COMPACTION_PROMPT.format(messages=excerpt)
            pricing = None
            if isinstance(self.llm, LLMClient):
                guards = get_guardrails()
                guards.check_open()
                guards.check_model(settings.llm_think_model)
                snapshot = guards.snapshot()
                pricing = [snapshot["cost_enabled"], [p for p in snapshot["prices"]
                    if p["provider"].rstrip("/") == self.llm.base_url.rstrip("/")
                    and p["model"] == settings.llm_think_model and p["operation"] == "chat"]]
            fingerprint = hashlib.sha256(dumps_json({
                "prompt": prompt,
                "source_ids": [r["id"] for r in rows],
                "model": settings.llm_think_model,
                "base_url": getattr(self.llm, "base_url", settings.llm_base_url),
                "api_key_hash": hashlib.sha256(getattr(self.llm, "api_key", settings.llm_api_key).encode()).hexdigest(),
                "temperature": settings.llm_temperature,
                "pricing": pricing,
            }).encode()).hexdigest()
            if not await self.db.execute_mod(
                "INSERT OR IGNORE INTO memory_generation_attempts(kind, scope, fingerprint, attempted_at)"
                " VALUES ('compaction', ?, ?, ?)",
                (channel_key, fingerprint, time.time()),
            ):
                return
            await self.db.execute_many(
                "INSERT OR IGNORE INTO compaction_attempt_sources(channel_key,message_id) VALUES(?,?)",
                [(channel_key, row["id"]) for row in rows],
            )
            raw = await self.llm.chat(
                [{"role": "user", "content": prompt}],
                model=settings.llm_think_model,
                temperature=settings.llm_temperature,
                session_id=channel_key,
            )
            summary, key_msgs = self._parse_compaction(raw)
            if not summary:
                log.warning("压缩总结为空，保留原始消息；相同来源不自动重试")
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
        except GuardrailBlocked:
            raise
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
        """审批决定：拒绝登记 denied；通过后再执行，并按真实结果登记 succeeded/failed。"""
        status = payload.get("status")
        tool_name = payload.get("tool_name")
        channel_key = payload.get("channel_key")
        args = payload.get("args") or {}
        if not channel_key or not tool_name:
            return
        action_key = f"approval:{payload.get('id')}"
        if status == "rejected":
            await self._log_action(
                source_key=action_key,
                name=tool_name,
                outcome="denied",
                detail="主人拒绝了这次操作，未执行",
                channel_key=channel_key,
            )
            return
        if status != "approved":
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
        if tool_name in ("sandbox_exec", "sandbox_shell"):
            # 能力缺失时沙箱没有执行：结局是 denied，不能进入“执行成功/失败”判定
            capability_error = self._sandbox_capability_error(tool_name)
            if capability_error:
                await self._log_action(
                    source_key=action_key,
                    name=tool_name,
                    outcome="denied",
                    detail=capability_error,
                    channel_key=channel_key,
                )
                await adapter.send(
                    channel, [text_segment(f"主人批准了，但这个操作执行不了：{capability_error}")]
                )
                return
        try:
            if tool_name in ("sandbox_exec", "sandbox_shell"):
                if tool_name == "sandbox_shell":
                    result, files = await self.sandbox.run_shell_with_files(args.get("commands", ""))
                else:
                    result, files = await self.sandbox.run_with_files(args.get("code", ""))
                if files:
                    await self._send_sandbox_files(channel, files)
            else:
                result = await self.plugins.invoke_tool(
                    tool_name, json.dumps(args, ensure_ascii=False), msg=None
                )
            outcome = self._tool_outcome(result) if result else "succeeded"
            await self._log_action(
                source_key=action_key,
                name=tool_name,
                outcome=outcome,
                detail=result,
                channel_key=channel_key,
            )
            text = f"主人批准了，我来帮你执行：\n{result}"
        except GuardrailBlocked as exc:
            await self._log_action(
                source_key=action_key,
                name=tool_name,
                outcome="denied",
                detail=str(exc),
                channel_key=channel_key,
            )
            text = f"对外 API 请求已暂停：{exc}。请在管理面板的禁令页处理。"
        except Exception as exc:
            await self._log_action(
                source_key=action_key,
                name=tool_name,
                outcome="failed",
                detail=f"{type(exc).__name__}: {exc}",
                channel_key=channel_key,
            )
            text = f"主人批准了，但我执行失败了：{exc}"
        await adapter.send(channel, [text_segment(text)])

    async def _on_approval_requested(self, payload: dict) -> None:
        """审批请求主动私聊通知主人(带完整参数,审批不再是盲批)。无 owner_binding 时跳过。"""
        binding = settings.owner_binding
        if not binding:
            return
        platform_s, _, ext_id = binding.partition(":")
        if not platform_s or not ext_id:
            return
        try:
            platform = Platform(platform_s)
        except ValueError:
            return
        adapter = self.adapters.get(platform)
        if not adapter:
            return
        args_text = json.dumps(payload.get("args") or {}, ensure_ascii=False, indent=1)
        if len(args_text) > 1500:
            args_text = args_text[:1500] + "\n…(截断,完整见面板审批页)"
        text = (
            f"🔔 审批请求 {payload.get('id')}\n"
            f"工具: {payload.get('tool_name')}\n"
            f"来自: {payload.get('requester_name') or payload.get('requester_id')}({payload.get('channel_key')})\n"
            f"参数:\n{args_text}\n"
            f"私聊回复 /允许 {payload.get('id')} 或 /拒绝 {payload.get('id')}"
        )
        channel = ChatChannel(platform=platform, channel_type=ChannelType.PRIVATE, channel_id=ext_id)
        try:
            await adapter.send(channel, [text_segment(text)])
        except Exception:
            log.warning("审批通知发送失败: %s", payload.get("id"), exc_info=True)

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

    async def _save_history(self, msg: ChatMessage, role: str) -> bool:
        # mock 模式回复是模板：落库会污染切回真实 LLM 后的上下文（PROGRESS #46）
        if role == "assistant" and self.llm.mock:
            return False
        if msg.msg_id:
            # 有平台消息 id 的入站消息按 id 去重：离线重推与掉线恢复可能重复投递同一条
            inserted = await self.db.execute_mod(
                "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name,"
                " segments_json, ts, platform_msg_id)"
                " SELECT ?,?,?,?,?,?,?,?,?"
                " WHERE NOT EXISTS (SELECT 1 FROM messages WHERE platform_msg_id = ?"
                " AND channel_key = ? AND sender_id = ? AND role = ?)",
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
                    msg.msg_id,
                    msg.channel.key(),
                    msg.sender_id,
                    role,
                ),
            )
            return inserted > 0
        # 无平台 id（控制台/测试台）：按内部 id 去重，重复处理同一消息不撞主键
        inserted = await self.db.execute_mod(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name,"
            " segments_json, ts, platform_msg_id)"
            " SELECT ?,?,?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM messages WHERE id = ?)",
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
                msg.id,
            ),
        )
        return inserted > 0

    async def _on_message_recalled(self, payload) -> None:
        """消息撤回：同时记录 recalled_at 与原有 archived 行为，并让关联经历立即失效。

        archived 只表示“退出短期历史”（压缩也用它），recalled_at 才是显式撤证；
        因此不再以 archived=0 为条件，已压缩的消息同样可以被撤回。
        """
        msg_id = payload.get("message_id") if isinstance(payload, dict) else None
        if not msg_id:
            return
        platform_id = str(msg_id)
        try:
            # 一行可能带多个平台 id（拆条回复逗号分隔），撤回任一条都要命中该行
            match = PLATFORM_ID_MATCH.format(column="platform_msg_id")
            rows = await self.db.query(
                f"SELECT DISTINCT channel_key FROM messages WHERE {match}",
                (platform_id,),
            )
            if not rows:
                return
            await self.db.execute(
                f"UPDATE messages SET archived=1, recalled_at=?"
                f" WHERE {match} AND COALESCE(recalled_at, 0)=0",
                (time.time(), platform_id),
            )
            for row in rows:
                await self.experience.recall_messages(row["channel_key"], platform_id)
                if self.growth is not None:
                    try:
                        # 支持证据被撤回后：立即退役失去全部支持的条目（理由标为撤回），
                        # select 本身也已即时排除，不必等下一轮固化
                        await self.growth.retire_withdrawn(row["channel_key"])
                    except Exception:
                        log.warning("成长证据失效联动失败: %s", platform_id, exc_info=True)
            log.info("消息已撤回并作废其经历来源: %s", platform_id)
        except Exception:
            log.warning("撤回处理失败: %s", msg_id, exc_info=True)

    async def _on_qq_request(self, payload) -> None:
        """好友/群申请事件落库：面板申请列表读取（NapCat 部分版本不支持好友申请查询，只能靠事件持久化）。

        INSERT OR IGNORE：同 flag 重复事件不覆盖 status（面板可能已标记 handled）。
        """
        if not isinstance(payload, dict) or not payload.get("flag"):
            return
        try:
            await self.db.execute(
                "INSERT OR IGNORE INTO qq_requests"
                "(flag, kind, sub_type, user_id, nickname, group_id, comment, req_time, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                (
                    str(payload["flag"]),
                    str(payload.get("kind") or ""),
                    str(payload.get("sub_type") or ""),
                    str(payload.get("user_id") or ""),
                    str(payload.get("nickname") or ""),
                    str(payload.get("group_id") or ""),
                    str(payload.get("comment") or ""),
                    payload.get("req_time") or 0,
                    time.time(),
                ),
            )
        except Exception:
            log.warning("QQ 申请落库失败: %s", payload.get("flag"), exc_info=True)

    async def _on_adapter_connected(self, payload) -> None:
        """适配器（重）连：断开超过 recovery_min_gap_s 才补拉掉线窗口内漏收的消息。

        首次连接（进程启动）不触发：QQ 自身的离线消息重推已兜底，避免与重推重复处理。
        """
        if not isinstance(payload, dict) or not payload.get("platform"):
            return
        platform = str(payload["platform"])
        disconnected_at = self._disconnected_at.pop(platform, None)
        if disconnected_at is None:
            return
        gap = time.time() - disconnected_at
        if not settings.recovery_enabled or gap < settings.recovery_min_gap_s:
            return
        if self._recovery_task is not None and not self._recovery_task.done():
            return  # 单飞：上次恢复还在跑
        log.info("连接恢复（断开 %.0fs），%.0fs 后补拉漏收消息", gap, settings.recovery_settle_s)
        try:
            self._recovery_task = asyncio.create_task(self._recover_missed(platform, disconnected_at))
        except RuntimeError:
            pass  # 事件循环已关闭（进程退出中）

    async def _on_adapter_disconnected(self, payload) -> None:
        if isinstance(payload, dict) and payload.get("platform"):
            self._disconnected_at[str(payload["platform"])] = time.time()

    async def _recover_missed(self, platform: str, since: float) -> None:
        """补拉掉线窗口内漏收的消息：先落库，再对该回的补回一句。

        不回复不该恢复的：
        - 只处理本次掉线窗口（since 之后）的消息，旧对话不翻案；
        - 通道里 bot 已说最后一句 → 对方没新话，不回；
        - 群聊仍要满足触发条件（@/引用 bot/提名），私聊尊重 private_policy；
        - 回复走正常限流，被限就只落库不回。
        """
        await asyncio.sleep(settings.recovery_settle_s)
        try:
            plat = Platform(platform)
        except ValueError:
            return
        adapter = self.adapters.get(plat)
        if adapter is None or not hasattr(adapter, "fetch_history"):
            return
        try:
            rows = await self.db.query(
                "SELECT key, channel_type, channel_id FROM channels WHERE platform=? "
                "ORDER BY last_active DESC LIMIT 50",
                (platform,),
            )
        except Exception:
            log.warning("掉线恢复：读取通道列表失败", exc_info=True)
            return
        saved_total, replied = 0, 0
        for row in rows:
            try:
                channel = ChatChannel(
                    platform=plat,
                    channel_type=ChannelType(row["channel_type"]),
                    channel_id=row["channel_id"],
                )
                history = await adapter.fetch_history(channel, limit=50)
                if not history or history[-1].is_self:
                    continue  # bot 说了最后一句 → 无需补回
                missed = [m for m in history if not m.is_self and m.timestamp > since - 30]
                if not missed:
                    continue
                lock = self._channel_locks.setdefault(channel.key(), asyncio.Lock())
                async with lock:
                    new_ids = set()
                    for m in missed:
                        if await self._save_history(m, "user"):
                            new_ids.add(m.id)
                    saved_total += len(new_ids)
                    target = missed[-1]
                    if target.id not in new_ids:
                        continue  # 实时收信已处理的消息不再补回
                    if plat == Platform.QQ and await self.db.kv_get(channel.key()) != "0":
                        continue
                    person = await self.identity.resolve(plat, target.sender_id, target.sender_name)
                    if await self._should_respond(target):
                        await self._reply(target, person)
                        replied += 1
            except GuardrailBlocked as exc:
                log.info("掉线恢复已暂停：%s", exc)
                return
            except Exception:
                log.warning("掉线恢复：通道 %s 处理失败", row.get("key"), exc_info=True)
        if saved_total or replied:
            log.info("掉线恢复完成：补拉 %d 条入站，补回 %d 个通道", saved_total, replied)

    async def _record_channel(self, channel: ChatChannel) -> None:
        await self.db.execute(
            "INSERT INTO channels(key, platform, channel_type, channel_id, last_active) "
            "VALUES(?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET last_active=excluded.last_active",
            (channel.key(), channel.platform.value, channel.channel_type.value, channel.channel_id, time.time()),
        )


    async def _load_history(self, channel_key: str) -> list[AgentTurn]:
        rows = await self.db.query(
            "SELECT role, content, ts, sender_name FROM messages WHERE channel_key=? AND role IN ('user','assistant') AND archived=0 "
            "ORDER BY ts DESC LIMIT ?",
            (channel_key, settings.history_turns * 2),
        )
        turns = [AgentTurn(role=r["role"], content=r["content"] or "", ts=r["ts"], sender_name=r["sender_name"] or "") for r in rows]
        turns.reverse()
        return turns
