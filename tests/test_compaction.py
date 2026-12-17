"""大上下文压缩与审批闸门集成测试。"""
import time

from botheart.core.bus import EventBus
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    Platform,
    text_segment,
)


class StubLLM:
    """可控回复的假 LLM（压缩/对话都返回固定内容）。"""

    mock = False

    def __init__(self, reply: str = "（stub 回复）"):
        self._reply = reply

    async def chat(self, messages, model=None, temperature=None, session_id=None):
        return self._reply

    async def stream_chat(self, messages, model=None, temperature=None, session_id=None):
        yield self._reply

    async def stream_chat_with_tools(self, messages, tools, model=None, session_id=None):
        yield ("content", self._reply)

    async def embed(self, texts):
        return [[0.0] * 8 for _ in texts]


def make_msg(text="你好") -> ChatMessage:
    return ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
        sender_id="10001",
        sender_name="小明",
        segments=[text_segment(text)],
        raw_text=text,
    )


async def make_orch(db, tmp_path, llm):
    from botheart.agent.emotion import EmotionEngine
    from botheart.agent.orchestrator import AgentOrchestrator
    from botheart.agent.persona import PersonaManager
    from botheart.adapters.base import Adapter, AdapterRegistry
    from botheart.core.approval import ApprovalService
    from botheart.identity import IdentityResolver
    from botheart.memory import MemoryConsolidator, MemoryRecallService, MemoryStore
    from botheart.plugins import PluginContext, PluginLoader
    from botheart.sandbox import SandboxManager
    from botheart.schemas.message import OutgoingMessage, PlatformProfile, extract_text

    class Cap(Adapter):
        platform = Platform.QQ

        def __init__(self, bus):
            super().__init__(bus)
            self.sent: list[str] = []

        async def start(self):
            pass

        async def stop(self):
            pass

        async def send(self, channel, segments):
            self.sent.append(extract_text(segments))
            return OutgoingMessage(channel=channel, segments=segments)

        async def get_profile(self):
            return PlatformProfile(platform=Platform.QQ, bot_id="bot001", bot_name="小芯", connected=True)

    bus = EventBus()
    adapters = AdapterRegistry()
    cap = Cap(bus)
    adapters.register(cap)
    store = MemoryStore(db, __import__("botheart.memory", fromlist=["VectorStore"]).VectorStore("t", "http://127.0.0.1:1", lambda x: None))
    recall = MemoryRecallService(db, store, None)
    con = MemoryConsolidator(db, store, llm)
    pm = PersonaManager(tmp_path / "persona.yaml")
    identity = IdentityResolver(db)
    approval = ApprovalService(db, bus)

    def ctx_builder():
        return PluginContext(bus=bus, db=db, llm=llm, adapters=adapters, memory_store=store, approval=approval)

    loader = PluginLoader(db, ctx_builder)
    await loader.load_all()
    sandbox = SandboxManager(enabled=False, image="", pool_size=0, timeout=30)
    orch = AgentOrchestrator(
        bus=bus, db=db, llm=llm, persona_mgr=pm, emotion=EmotionEngine(),
        memory_store=store, recall_svc=recall, consolidator=con, plugins=loader,
        sandbox=sandbox, identity=identity, adapters=adapters, approval=approval,
    )
    await orch.start()
    return orch, cap


async def test_compaction_summarizes_and_prunes(db, tmp_path):
    """历史超阈值时压缩：生成摘要、删除旧消息、关键原话保留。"""
    import json

    reply = json.dumps({"summary": "他们聊了很久的天", "key_messages": ["她喜欢年糕"]}, ensure_ascii=False)
    orch, _ = await make_orch(db, tmp_path, StubLLM(reply))
    ch = "qq:private:10001"
    # 灌入 70 条历史（超过默认阈值 60），其中包含关键原话“她喜欢年糕”以匹配原话保真校验
    for i in range(70):
        await orch._save_history(
            ChatMessage(
                platform=Platform.QQ,
                channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
                sender_id="10001", sender_name="小明",
                raw_text="她喜欢年糕" if i == 5 else f"第 {i} 句话", timestamp=time.time() + i,
            ),
            "user",
        )
    await orch._maybe_compact(ch)
    compacted = await orch._get_compacted(ch)
    assert compacted is not None
    assert "聊了很久" in compacted["summary"]
    assert compacted["key_messages"] == ["她喜欢年糕"]
    # 压缩后原文归档保留（不再删除）：70 条全在，其中 batch 30 条标记 archived
    rows = await db.query("SELECT COUNT(*) AS c FROM messages WHERE channel_key=?", (ch,))
    archived = await db.query(
        "SELECT COUNT(*) AS c FROM messages WHERE channel_key=? AND archived=1", (ch,)
    )
    assert rows[0]["c"] == 70
    assert archived[0]["c"] == 30


async def test_compaction_archives_by_id_not_ts(db, tmp_path):
    """同秒多条消息时只归档进摘要的 batch，避免 ts IN 误归档未摘要消息。"""
    import json

    reply = json.dumps({"summary": "同秒测试", "key_messages": []}, ensure_ascii=False)
    orch, _ = await make_orch(db, tmp_path, StubLLM(reply))
    ch = "qq:private:10001"
    t0 = time.time()
    # 前 35 条共用同一 ts（模拟同秒连发），再补 35 条递增 ts，共 70 条
    for i in range(35):
        await orch._save_history(
            ChatMessage(
                platform=Platform.QQ,
                channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
                sender_id="10001", sender_name="小明",
                raw_text=f"同秒第 {i} 句", timestamp=t0,
            ),
            "user",
        )
    for i in range(35):
        await orch._save_history(
            ChatMessage(
                platform=Platform.QQ,
                channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
                sender_id="10001", sender_name="小明",
                raw_text=f"后续第 {i} 句", timestamp=t0 + 1 + i,
            ),
            "user",
        )
    await orch._maybe_compact(ch)
    archived = await db.query(
        "SELECT COUNT(*) AS c FROM messages WHERE channel_key=? AND archived=1", (ch,)
    )
    # 恰好归档 30 条（batch 上限），同 ts 的第 31~35 条不被连带归档
    assert archived[0]["c"] == 30


async def test_compaction_parses_fenced_json(db, tmp_path):
    """容忍 LLM 输出带 ```json 围栏。"""
    orch, _ = await make_orch(db, tmp_path, StubLLM("```json\n{\"summary\": \"有围栏的摘要\"}\n```"))
    summary, key_msgs, structured = orch._parse_compaction("```json\n{\"summary\": \"有围栏的摘要\", \"key_messages\": []}\n```")
    assert summary == "有围栏的摘要"
    assert key_msgs == []
    assert structured is True


async def test_compaction_skipped_in_mock_mode(db, tmp_path, llm_mock):
    """mock 模式不产生摘要。"""
    orch, _ = await make_orch(db, tmp_path, llm_mock)
    ch = "qq:private:10001"
    for i in range(70):
        await orch._save_history(
            ChatMessage(
                platform=Platform.QQ,
                channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
                sender_id="10001", sender_name="小明",
                raw_text=f"第 {i} 句话", timestamp=time.time() + i,
            ),
            "user",
        )
    await orch._maybe_compact(ch)
    assert await orch._get_compacted(ch) is None


async def test_sensitive_tool_requires_approval(db, tmp_path):
    """敏感工具被闸门拦截并生成审批单。"""
    orch, cap = await make_orch(db, tmp_path, StubLLM())
    async def _allow_tool(*args, **kwargs):
        return ""
    orch.plugins.authorize_tool = _allow_tool
    orch.plugins.requires_approval = lambda name, **kw: name == "danger_tool"
    msg = make_msg()
    await orch._save_history(msg, "user")
    text = await orch._exec_tool("danger_tool", '{"x": 1}', msg)
    assert "审批中" in text
    items = await orch.approval.list(status="pending")
    assert len(items) == 1 and items[0]["tool_name"] == "danger_tool"


async def test_approval_approved_auto_executes(db, tmp_path):
    """审批通过后自动执行并主动告知来源会话。"""
    orch, cap = await make_orch(db, tmp_path, StubLLM())
    async def _allow_tool(*args, **kwargs):
        return ""
    orch.plugins.authorize_tool = _allow_tool
    orch.plugins.requires_approval = lambda name, **kw: name == "danger_tool"
    async def _invoke(name, args, **kwargs):
        return "已执行 danger_tool"
    orch.plugins.invoke_tool = _invoke
    msg = make_msg()
    await db.kv_set(msg.channel.key(), "0")
    await orch._save_history(msg, "user")
    await orch._exec_tool("danger_tool", "{}", msg)
    aid = (await orch.approval.list(status="pending"))[0]["id"]
    await orch.approval.decide(aid, "approve", "主人")
    assert cap.sent, "批准后应主动告知"
    assert "主人批准了" in cap.sent[-1]

async def test_compaction_persists_summary_memory(db, tmp_path):
    """压缩摘要落为 SEMANTIC 记忆（私聊按绑定归属 person，可检索/画像聚合）。"""
    import json

    reply = json.dumps({"summary": "他们聊了很久的天", "key_messages": ["她喜欢年糕"]}, ensure_ascii=False)
    orch, _ = await make_orch(db, tmp_path, StubLLM(reply))
    # 绑定 10001 到 person p1
    await orch.identity.resolve(Platform.QQ, "10001", "小明")
    ch = "qq:private:10001"
    for i in range(70):
        await orch._save_history(
            ChatMessage(
                platform=Platform.QQ,
                channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
                sender_id="10001", sender_name="小明",
                raw_text="她喜欢年糕" if i == 5 else f"第 {i} 句话", timestamp=time.time() + i,
            ),
            "user",
        )
    await orch._maybe_compact(ch)
    rows = await db.query(
        "SELECT person_id, content, source_type, status FROM memories WHERE source_type='compaction'"
    )
    assert len(rows) == 1
    assert rows[0]["person_id"] != "global"
    assert "聊了很久" in rows[0]["content"]
    assert "她喜欢年糕" in rows[0]["content"]


async def test_compaction_group_chat_no_memory(db, tmp_path):
    """群聊压缩摘要不落记忆（跨说话人内容防泄露到其他人物召回）。"""
    import json

    reply = json.dumps({"summary": "群里聊了很多", "key_messages": []}, ensure_ascii=False)
    orch, _ = await make_orch(db, tmp_path, StubLLM(reply))
    ch = "qq:group:20001"
    for i in range(70):
        await orch._save_history(
            ChatMessage(
                platform=Platform.QQ,
                channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="20001"),
                sender_id="10001", sender_name="小明",
                raw_text=f"第 {i} 句话", timestamp=time.time() + i,
            ),
            "user",
        )
    await orch._maybe_compact(ch)
    rows = await db.query("SELECT COUNT(*) AS c FROM memories")
    assert rows[0]["c"] == 0
    # 但 kv 摘要仍保留（供群聊上下文注入）
    assert await orch._get_compacted(ch) is not None

async def test_should_respond_short_name_no_substring(db, tmp_path):
    """单字人设名不做子串匹配：含「心」的普通群消息不触发，@ 与引用仍触发。"""
    orch, _ = await make_orch(db, tmp_path, StubLLM())
    # 人设名「心」是单字（data/persona.yaml），「开心」不应误触发
    m = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="20001"),
        sender_id="10001", sender_name="小明",
        segments=[text_segment("今天很开心")],
        raw_text="今天很开心",
    )
    assert not await orch._should_respond(m)
    # 被 @ 时仍触发（AT 段指向机器人）
    m2 = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="20001"),
        sender_id="10001", sender_name="小明",
        segments=[text_segment("在吗"), __import__("botheart.schemas.message", fromlist=["Segment"]).Segment(type=__import__("botheart.schemas.message", fromlist=["SegmentType"]).SegmentType.AT, data={"qq": "bot001"})],
        raw_text="在吗",
    )
    assert await orch._should_respond(m2)


async def test_should_respond_long_name_substring(db, tmp_path):
    """多字人设名保留子串匹配。"""
    orch, _ = await make_orch(db, tmp_path, StubLLM())
    # 临时把名字改成双字验证子串匹配仍生效
    card = orch.persona.get()
    card.name = "小芯"
    await orch.persona.save(card)
    m = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="20001"),
        sender_id="10001", sender_name="小明",
        segments=[text_segment("小芯在吗")],
        raw_text="小芯在吗",
    )
    assert await orch._should_respond(m)
