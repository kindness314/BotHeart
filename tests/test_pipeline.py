"""端到端流水线测试：编排器在 mock LLM 下的行为。"""
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from botheart.adapters.base import Adapter, AdapterRegistry
from botheart.agent.emotion import EmotionEngine
from botheart.agent.growth import GrowthService
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.persona import PersonaManager
from botheart.core.bus import EventBus
from botheart.identity import IdentityResolver
from botheart.memory import MemoryConsolidator, MemoryRecallService, MemoryStore
from botheart.plugins import PluginContext, PluginLoader
from botheart.core.llm import LLMClient
from botheart.sandbox import SandboxManager
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    OutgoingMessage,
    Platform,
    PlatformProfile,
    Segment,
    SegmentType,
    extract_text,
    text_segment,
)



class FakeRealLLM(LLMClient):
    """非 mock 的 LLM 桩：返回固定文本，用于验证真实路径的落库等行为。"""

    def __init__(self):
        super().__init__("http://stub/v1", "sk-stub", mock=False)
        self._client = object()  # 绕过父类 mock=False 的 _client 断言

    async def stream_chat(self, messages, model=None, temperature=None, session_id=None):
        yield "（测试回复）这是真实路径的回复"

    async def stream_chat_with_tools(self, messages, tools=None, model=None, temperature=None, session_id=None):
        yield ("content", "（测试回复）这是真实路径的回复")

    async def chat(self, messages, model=None, temperature=None, session_id=None):
        return "（测试回复）这是真实路径的回复"

    async def embed(self, texts, model=None):
        return [[0.0] * 64 for _ in texts]

class FakeQQAdapter(Adapter):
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

    async def get_message(self, msg_id):
        """测试桩：按消息 id 返回被引用消息（与 orchestrator 的引用判定配合）。"""
        table = {
            "m-bot-1": {"sender_id": "bot001", "sender_name": "小芯", "text": "今天天气不错"},
            "m-other-1": {"sender_id": "10002", "sender_name": "李四", "text": "在吗"},
        }
        return table.get(msg_id)


async def make_orch(db, tmp_path, llm_mock, vector_offline, adapter_factory=FakeQQAdapter, growth=None):
    from botheart.core.approval import ApprovalService

    bus = EventBus()
    adapters = AdapterRegistry()
    qq = adapter_factory(bus)
    adapters.register(qq)
    store = MemoryStore(db, vector_offline)
    recall = MemoryRecallService(db, store, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    pm = PersonaManager(tmp_path / "persona.yaml")
    identity = IdentityResolver(db)
    approval = ApprovalService(db, bus)

    def ctx_builder():
        return PluginContext(
            bus=bus, db=db, llm=llm_mock, adapters=adapters,
            memory_store=store, approval=approval,
        )

    loader = PluginLoader(db, ctx_builder)
    await loader.load_all()
    sandbox = SandboxManager(enabled=False, image="", pool_size=0, timeout=30)
    orch = AgentOrchestrator(
        bus=bus, db=db, llm=llm_mock, persona_mgr=pm, emotion=EmotionEngine(),
        memory_store=store, recall_svc=recall, consolidator=con, plugins=loader,
        sandbox=sandbox, identity=identity, adapters=adapters, approval=approval,
        growth=growth,
    )
    await orch.start()
    return orch, qq


async def test_handle_text_returns_reply(db, tmp_path, llm_mock, vector_offline):
    orch, _ = await make_orch(db, tmp_path, llm_mock, vector_offline)
    reply = await orch.handle_text("你好呀")
    assert "模拟回复" in reply
    rows = await db.query("SELECT COUNT(*) AS c FROM messages WHERE channel_key='console:private:console'")
    assert rows[0]["c"] >= 1


async def test_handle_text_records_console_channel_once(db, tmp_path, llm_mock, vector_offline):
    """测试台对话登记真实通道：首次创建 console:private:console，重复调用不新增行。"""
    orch, _ = await make_orch(db, tmp_path, llm_mock, vector_offline)
    await orch.handle_text("第一句")
    rows = await db.query("SELECT key FROM channels")
    assert [row["key"] for row in rows] == ["console:private:console"]

    await orch.handle_text("第二句")
    rows = await db.query("SELECT COUNT(*) AS c FROM channels")
    assert rows[0]["c"] == 1


async def test_start_is_idempotent(db, tmp_path, llm_mock, vector_offline, monkeypatch):
    """start() 重复调用不重复订阅：一条消息只触发一次回复（防重复发送）。"""
    from botheart.config import settings

    monkeypatch.setattr(settings, "rate_cool_down_s", 0.0)
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
        sender_id="10001", sender_name="张三",
        segments=[text_segment("在吗")], raw_text="在吗",
    )
    await orch.handle_message(msg)  # 第一次正常回复，取基线
    first = len(qq.sent)
    qq.sent.clear()
    await orch.start()  # make_orch 已 start 一次，这里再 start（重复订阅）
    await orch.handle_message(msg)
    assert len(qq.sent) == first, "重复 start 不应导致重复回复"


async def test_handle_text_saves_assistant_history(db, tmp_path, vector_offline):
    """真实 LLM 路径：测试台回复落库为 assistant 消息（多轮对话连贯）。"""
    orch, _ = await make_orch(db, tmp_path, FakeRealLLM(), vector_offline)
    await orch.handle_text("你好呀")
    rows = await db.query(
        "SELECT role, content FROM messages WHERE channel_key='console:private:console' ORDER BY ts"
    )
    assert [r["role"] for r in rows] == ["user", "assistant"]
    assert "这是真实路径的回复" in rows[1]["content"]


async def test_mock_reply_not_saved_to_history(db, tmp_path, llm_mock, vector_offline):
    """mock 模式的模板回复不落库：避免污染切回真实 LLM 后的上下文（PROGRESS #46）。"""
    orch, _ = await make_orch(db, tmp_path, llm_mock, vector_offline)
    await orch.handle_text("你好呀")
    rows = await db.query(
        "SELECT role FROM messages WHERE channel_key='console:private:console' ORDER BY ts"
    )
    assert [r["role"] for r in rows] == ["user"], "mock 回复不应进入历史"




async def test_group_message_without_mention_skipped(db, tmp_path, llm_mock, vector_offline):
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1"),
        sender_id="10001", sender_name="张三",
        segments=[text_segment("今天天气不错")], raw_text="今天天气不错",
    )
    await orch.handle_message(msg)
    assert qq.sent == [], "群聊未 @ 不应回复"


async def test_group_message_mentioned_replies(db, tmp_path, llm_mock, vector_offline):
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    await db.kv_set("qq:group:g1", "0")
    at = Segment(type=SegmentType.AT, data={"qq": "bot001"})
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1"),
        sender_id="10001", sender_name="张三",
        segments=[at, text_segment("在吗")], raw_text="@ 在吗",
    )
    await orch.handle_message(msg)
    assert qq.sent, "被 @ 应回复"


async def test_self_message_ignored(db, tmp_path, llm_mock, vector_offline):
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
        sender_id="bot001", sender_name="小芯",
        segments=[text_segment("我自己说的话")], raw_text="我自己说的话", is_self=True,
    )
    await orch.handle_message(msg)
    assert qq.sent == []

async def test_group_reply_to_bot_triggers(db, tmp_path, llm_mock, vector_offline):
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    await db.kv_set("qq:group:g1", "0")
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1"),
        sender_id="10001", sender_name="张三",
        segments=[
            Segment(type=SegmentType.REPLY, data={"id": "m-bot-1"}),
            text_segment("谢谢"),
        ],
        raw_text="[引用] 谢谢",
        msg_id="in-1",
    )
    await orch.handle_message(msg)
    assert qq.sent, "回复（引用）机器人消息应触发回复"


async def test_group_reply_to_other_skipped(db, tmp_path, llm_mock, vector_offline):
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1"),
        sender_id="10001", sender_name="张三",
        segments=[
            Segment(type=SegmentType.REPLY, data={"id": "m-other-1"}),
            text_segment("哈哈哈"),
        ],
        raw_text="[引用] 哈哈哈",
        msg_id="in-2",
    )
    await orch.handle_message(msg)
    assert qq.sent == [], "引用别人的消息不应回复"


async def test_poke_triggers_reply(db, tmp_path, llm_mock, vector_offline):
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    await db.kv_set("qq:group:g1", "0")
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1"),
        sender_id="10001", sender_name="张三",
        segments=[text_segment("张三戳了戳你")],
        raw_text="张三戳了戳你",
        trigger="poke",
    )
    await orch.handle_message(msg)
    assert qq.sent, "被戳一戳应回复"

async def test_recall_archives_message(db, tmp_path, llm_mock, vector_offline):
    """撤回消息被标记归档，不再进入上下文。"""
    orch, _ = await make_orch(db, tmp_path, llm_mock, vector_offline)
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
        sender_id="u1", sender_name="路人",
        segments=[text_segment("你好")], raw_text="你好", msg_id="plat-1",
    )
    await orch._save_history(msg, "user")
    await orch._on_message_recalled({"message_id": "plat-1"})
    row = await db.query_one("SELECT archived FROM messages WHERE platform_msg_id='plat-1'")
    assert row and row["archived"] == 1
    history = await orch._load_history("qq:private:10001")
    assert history == []


async def test_private_policy_owner_blocks_stranger(db, tmp_path, llm_mock, vector_offline, monkeypatch):
    """私聊策略 owner：非主人私聊不回复。"""
    from botheart.config import settings

    monkeypatch.setattr(settings, "private_policy", "owner")
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
        sender_id="10001", sender_name="路人",
        segments=[text_segment("在吗")], raw_text="在吗",
    )
    await orch.handle_message(msg)
    assert qq.sent == [], "非主人私聊不应回复"


async def test_group_blocklist_ignored(db, tmp_path, llm_mock, vector_offline, monkeypatch):
    """群黑名单：即使被 @ 也不回复。"""
    from botheart.config import settings

    monkeypatch.setattr(settings, "group_block", "g1")
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    at = Segment(type=SegmentType.AT, data={"qq": "bot001"})
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1"),
        sender_id="10001", sender_name="张三",
        segments=[at, text_segment("在吗")], raw_text="@ 在吗",
    )
    await orch.handle_message(msg)
    assert qq.sent == [], "黑名单群不应回复"

async def test_rate_limit_skips_second_reply(db, tmp_path, llm_mock, vector_offline, monkeypatch):
    """限流：冷却间隔内同通道第二条消息被跳过（防刷额度）。"""
    from botheart.config import settings

    monkeypatch.setattr(settings, "rate_cool_down_s", 60.0)
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    await db.kv_set("qq:private:10001", "0")
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
        sender_id="10001", sender_name="张三",
        segments=[text_segment("在吗")], raw_text="在吗",
    )
    await orch.handle_message(msg)
    first = len(qq.sent)
    assert first >= 1
    await orch.handle_message(msg)
    assert len(qq.sent) == first, "冷却期内第二条消息应被限流跳过"

async def test_poke_not_rate_limited(db, tmp_path, llm_mock, vector_offline, monkeypatch):
    """戳一戳豁免冷却限流：连续戳两次都应回复。"""
    from botheart.config import settings

    monkeypatch.setattr(settings, "rate_cool_down_s", 60.0)
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    await db.kv_set("qq:group:g1", "0")
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1"),
        sender_id="10001", sender_name="张三",
        segments=[text_segment("张三戳了戳你")], raw_text="张三戳了戳你",
        trigger="poke",
    )
    await orch.handle_message(msg)
    await orch.handle_message(msg)
    assert len(qq.sent) >= 2, "戳一戳不受冷却限流影响"

async def test_proactive_message_saved_to_history(db, tmp_path, llm_mock, vector_offline):
    """主动问候落库为 assistant 历史：用户回复时上下文包含 bot 的问候。"""
    orch, qq = await make_orch(db, tmp_path, FakeRealLLM(), vector_offline)
    person = await orch.identity.resolve(Platform.QQ, "10001", "小明")
    await db.kv_set("qq:private:10001", "0")
    channel = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
    await orch.proactive_message(person, channel)
    assert qq.sent, "主动消息应发送"
    rows = await db.query(
        "SELECT role, content FROM messages WHERE channel_key='qq:private:10001' AND role='assistant'"
    )
    assert len(rows) == 1
    assert "这是真实路径的回复" in rows[0]["content"]


# ---- 成长倾向注入：正常/流式、工具后续、主动消息（Task 7） ----


async def add_active_trait(
    db,
    *,
    item_id="g1",
    person_id,
    channel_key,
    content="我好像越来越喜欢爵士乐",
    condition="",
    platform_msg_id="",
):
    """直接写一条 active trait（+ 一条支持经历），只用于对话路径的确定性测试。"""
    from botheart.agent.growth import _content_key

    now = time.time()
    exp_id = f"exp-{item_id}"
    if platform_msg_id:
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name,"
            " segments_json, ts, platform_msg_id, archived)"
            " VALUES(?,?,?,?,?,?,?,?,?,0)",
            (
                f"m-{item_id}",
                channel_key,
                "user",
                "这周我们聊了很多爵士乐",
                "u1",
                "小明",
                "[]",
                now,
                platform_msg_id,
            ),
        )
    await db.execute(
        "INSERT INTO experiences(id, source_key, episode_id, actor, person_id, channel_key,"
        " content, occurred_at, invalidated_at) VALUES(?,?,?,?,?,?,?,?,0)",
        (exp_id, f"ev:{exp_id}", f"ep-{exp_id}", "user", person_id, channel_key, "这周我们聊了很多爵士乐", now),
    )
    if platform_msg_id:
        await db.execute(
            "INSERT INTO experience_sources(experience_id, message_id) VALUES(?,?)",
            (exp_id, f"m-{item_id}"),
        )
    await db.execute(
        "INSERT INTO growth_items(id, person_id, channel_key, content, content_key, subject, scope,"
        " kind, status, condition, revision, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,2,?,?)",
        (
            item_id,
            person_id,
            channel_key,
            content,
            _content_key(content),
            "self",
            "relation",
            "trait",
            "active",
            condition,
            now,
            now,
        ),
    )
    await db.execute(
        "INSERT INTO growth_evidence(item_id, experience_id, role, revision, fingerprint, added_at)"
        " VALUES(?,?,?,?,?,?)",
        (item_id, exp_id, "support", 2, "f", now),
    )


class GrowthProbeLLM(FakeRealLLM):
    """非 mock 替身：记录收到的 messages，并按 system 里有无成长段选择回复。

    替身只用来让「成长段是否到达模型」成为确定性边界；它不能证明真实模型的
    人格变化（那需要 P5 的真实模型对照）。
    """

    def __init__(
        self,
        *,
        marker="爵士乐",
        with_trait="我最近确实越来越喜欢爵士乐",
        without="今天想聊点别的",
    ):
        super().__init__()
        self.marker = marker
        self.with_trait = with_trait
        self.without = without
        self.calls: list[list[dict]] = []
        self.chat_calls: list[list[dict]] = []

    def _choose(self, messages, bucket) -> str:
        bucket.append([dict(m) for m in messages])
        system = messages[0]["content"] if messages else ""
        return self.with_trait if self.marker in system else self.without

    async def stream_chat(self, messages, model=None, temperature=None, session_id=None):
        yield self._choose(messages, self.calls)

    async def stream_chat_with_tools(self, messages, tools=None, model=None, temperature=None, session_id=None):
        yield ("content", self._choose(messages, self.calls))

    async def chat(self, messages, model=None, temperature=None, session_id=None):
        return self._choose(messages, self.chat_calls)


def _private_msg(sender_id, text, name="小明", msg_id=""):
    return ChatMessage(
        id=msg_id,
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id=sender_id),
        sender_id=sender_id,
        sender_name=name,
        segments=[text_segment(text)],
        raw_text=text,
    )


def _group_msg(sender_id, text, name="小明", msg_id=""):
    return ChatMessage(
        id=msg_id,
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1"),
        sender_id=sender_id,
        sender_name=name,
        segments=[Segment(type=SegmentType.AT, data={"qq": "bot001"}), text_segment(text)],
        raw_text=f"@ {text}",
        mentioned=True,
    )


def _no_wait(monkeypatch):
    from botheart.config import settings

    monkeypatch.setattr(settings, "rate_cool_down_s", 0.0)
    monkeypatch.setattr(settings, "reply_min_interval_s", 0.0)


async def test_growth_trait_reaches_reply_only_in_its_context(db, tmp_path, vector_offline, monkeypatch):
    """pA 私聊形成的 active trait 影响 pA 的回复策略；pB/群聊拿不到。"""
    _no_wait(monkeypatch)
    llm = GrowthProbeLLM()
    orch, qq = await make_orch(db, tmp_path, llm, vector_offline, growth=GrowthService(db, llm))
    person_a = await orch.identity.resolve(Platform.QQ, "10001", "小明")
    await add_active_trait(db, person_id=person_a.id, channel_key="qq:private:10001")
    await db.kv_set("qq:private:10001", "0")

    await orch.handle_message(_private_msg("10001", "在吗"))
    assert qq.sent[-1] == llm.with_trait
    system = llm.calls[-1][0]["content"]
    assert "人格公理" in system  # 默认宪法非空，仍注入成长段
    assert "# 成长倾向" in system and "- 我好像越来越喜欢爵士乐" in system
    assert system.index("# 初始气质") < system.index("# 成长倾向")

    # pB：同一进程、另一段关系，不加载 pA 的成长
    qq.sent.clear()
    await db.kv_set("qq:private:10002", "0")
    await orch.handle_message(_private_msg("10002", "在吗", "小红"))
    assert qq.sent[-1] == llm.without
    assert "# 成长倾向" not in llm.calls[-1][0]["content"]

    # 群聊：同一发送者在群里也拿不到私聊形成的认识
    qq.sent.clear()
    await db.kv_set("qq:group:g1", "0")
    await orch.handle_message(_group_msg("10001", "在吗"))
    assert qq.sent[-1] == llm.without
    assert "# 成长倾向" not in llm.calls[-1][0]["content"]


async def test_growth_trait_stops_injecting_right_after_evidence_recall(
    db, tmp_path, vector_offline, monkeypatch
):
    """关键证据撤回后，下一次真实回复立即不再注入（不等固化或重启）。"""
    from botheart.memory.experience import ExperienceStore

    _no_wait(monkeypatch)
    llm = GrowthProbeLLM()
    orch, qq = await make_orch(db, tmp_path, llm, vector_offline, growth=GrowthService(db, llm))
    person = await orch.identity.resolve(Platform.QQ, "10001", "小明")
    await add_active_trait(
        db, person_id=person.id, channel_key="qq:private:10001", platform_msg_id="pm-g1"
    )
    await db.kv_set("qq:private:10001", "0")

    await orch.handle_message(_private_msg("10001", "在吗"))
    assert qq.sent[-1] == llm.with_trait
    assert "# 成长倾向" in llm.calls[-1][0]["content"]

    assert await ExperienceStore(db).recall_messages("qq:private:10001", "pm-g1") == 1
    qq.sent.clear()
    await orch.handle_message(_private_msg("10001", "还在吗"))
    assert qq.sent[-1] == llm.without
    assert "# 成长倾向" not in llm.calls[-1][0]["content"]


async def test_proactive_message_uses_same_growth_context(db, tmp_path, vector_offline):
    """主动消息路径与普通回复同口径：只有对应上下文的 active trait 生效。"""
    llm = GrowthProbeLLM()
    orch, qq = await make_orch(db, tmp_path, llm, vector_offline, growth=GrowthService(db, llm))
    person = await orch.identity.resolve(Platform.QQ, "10001", "小明")
    await add_active_trait(db, person_id=person.id, channel_key="qq:private:10001")
    await db.kv_set("qq:private:10001", "0")
    channel = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")

    assert await orch.proactive_message(person, channel) is True
    assert qq.sent[-1] == llm.with_trait
    system = llm.chat_calls[-1][0]["content"]
    assert "# 成长倾向" in system and "- 我好像越来越喜欢爵士乐" in system

    other = await orch.identity.resolve(Platform.QQ, "10002", "小红")
    await db.kv_set("qq:private:10002", "0")
    channel2 = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10002")
    assert await orch.proactive_message(other, channel2) is True
    assert "# 成长倾向" not in llm.chat_calls[-1][0]["content"]


async def test_tool_round_keeps_growth_section(db, tmp_path, vector_offline, monkeypatch):
    """工具后续轮沿用同一 system prompt：第二轮仍带成长段。"""
    _no_wait(monkeypatch)

    class ToolThenTextLLM(GrowthProbeLLM):
        def __init__(self):
            super().__init__()
            self.rounds = 0

        async def stream_chat_with_tools(self, messages, tools=None, model=None, temperature=None, session_id=None):
            self.calls.append([dict(m) for m in messages])
            self.rounds += 1
            if self.rounds == 1:
                yield (
                    "tool_calls",
                    [{"id": "call-1", "name": "calculate", "arguments": '{"expression": "1+1"}'}],
                )
            else:
                yield ("content", "算好了，是 2。")

    llm = ToolThenTextLLM()
    orch, qq = await make_orch(db, tmp_path, llm, vector_offline, growth=GrowthService(db, llm))
    monkeypatch.setattr(
        orch.plugins,
        "get_tools",
        lambda: [
            {
                "type": "function",
                "function": {
                    "name": "calculate",
                    "description": "计算",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
    )
    person = await orch.identity.resolve(Platform.QQ, "10001", "小明")
    await add_active_trait(db, person_id=person.id, channel_key="qq:private:10001")
    await db.kv_set("qq:private:10001", "0")

    await orch.handle_message(_private_msg("10001", "帮我算 1+1"))
    assert llm.rounds == 2, f"应先调用工具再回答，实际 {llm.rounds} 轮"
    for call in llm.calls:
        assert "# 成长倾向" in call[0]["content"]
        assert "- 我好像越来越喜欢爵士乐" in call[0]["content"]


class FailingGrowth:
    """select_context 直接抛错：验证成长故障不阻断回复。"""

    async def select_context(self, context, limit=6):
        raise RuntimeError("growth db down")


async def test_growth_select_failure_keeps_reply_and_warns(db, tmp_path, llm_mock, vector_offline, caplog, monkeypatch):
    """成长读取失败：当轮不注入，但回复照常完成并留下 warning。"""
    _no_wait(monkeypatch)
    orch, qq = await make_orch(
        db, tmp_path, llm_mock, vector_offline, growth=FailingGrowth()
    )
    await db.kv_set("qq:private:10001", "0")
    with caplog.at_level(logging.WARNING, logger="botheart.agent.orchestrator"):
        await orch.handle_message(_private_msg("10001", "在吗"))
    assert len(qq.sent) == 1, "成长故障不应阻断回复"
    assert any("成长倾向读取失败" in r.getMessage() for r in caplog.records)


async def test_missing_growth_service_warns_once(db, tmp_path, llm_mock, vector_offline, caplog, monkeypatch):
    """未装配 GrowthService：首次使用提示一次，避免每轮刷屏，回复不受影响。"""
    _no_wait(monkeypatch)
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)  # growth=None
    await db.kv_set("qq:private:10001", "0")
    with caplog.at_level(logging.WARNING, logger="botheart.agent.orchestrator"):
        await orch.handle_message(_private_msg("10001", "在吗"))
        await orch.handle_message(_private_msg("10001", "还在吗"))
    assert len(qq.sent) == 2
    misses = [r for r in caplog.records if "成长服务未装配" in r.getMessage()]
    assert len(misses) == 1, f"只应提示一次，实际 {len(misses)} 次"


async def test_bare_orchestrator_without_growth_attribute_still_replies(caplog):
    """object.__new__ 手工装配、根本没有 growth 属性：回复路径不抛异常，成长段为空。"""
    orch = object.__new__(AgentOrchestrator)  # 不跑 __init__，只装回复所需依赖
    orch._load_history = AsyncMock(return_value=[])
    orch._get_compacted = AsyncMock(return_value=None)
    orch._quoted = {}
    orch.db = SimpleNamespace(query_one=AsyncMock(return_value=None))
    orch.recall_svc = SimpleNamespace(
        embed_query=AsyncMock(return_value=[]), recall=AsyncMock(return_value=[])
    )
    orch.persona = SimpleNamespace(
        get=Mock(return_value=None), build_system_prompt=Mock(return_value="system")
    )
    orch.emotion = SimpleNamespace(get_state=Mock(return_value=None))
    orch.plugins = SimpleNamespace(get_tools=lambda: [])
    orch.sandbox = SimpleNamespace(available=False)

    async def stream(messages, **kwargs):
        yield "完成"

    orch.llm = SimpleNamespace(mock=True, stream_chat=stream)

    with caplog.at_level(logging.WARNING, logger="botheart.agent.orchestrator"):
        result = await orch._generate_reply_inner(_private_msg("10001", "在吗"), SimpleNamespace(id="p1"))
        await orch._generate_reply_inner(_private_msg("10001", "还在吗"), SimpleNamespace(id="p1"))

    assert result.text == "完成"
    assert orch.persona.build_system_prompt.call_args.kwargs["growth_context"] == ""
    misses = [r for r in caplog.records if "成长服务未装配" in r.getMessage()]
    assert len(misses) == 1, f"缺少 growth 属性只应提示一次，实际 {len(misses)} 次"


class RecAdapter(FakeQQAdapter):
    """记录发送 segments（含 REPLY）与表情贴标的适配器桩。"""

    def __init__(self, bus):
        super().__init__(bus)
        self.sent_parts: list[list] = []
        self.emoji_taps: list[tuple] = []

    async def send(self, channel, segments):
        self.sent_parts.append(segments)
        self.sent.append(extract_text(segments))
        return OutgoingMessage(channel=channel, segments=segments)

    async def add_emoji_like(self, message_id, emoji_id):
        self.emoji_taps.append((str(message_id), int(emoji_id)))


class MultiLLM(FakeRealLLM):
    """返回多句的 LLM 桩：验证拆条/合并/引用/表情。"""

    def __init__(self, sentences):
        super().__init__()
        self.sentences = sentences

    async def stream_chat(self, messages, model=None, temperature=None, session_id=None):
        for s in self.sentences:
            yield s

    async def stream_chat_with_tools(self, messages, tools=None, model=None, temperature=None, session_id=None):
        # 工具常驻后对话走工具轮；桩不产生工具调用，等价于 stream_chat
        for s in self.sentences:
            yield ("content", s)


async def test_group_reply_reference_emoji_merge(db, tmp_path, vector_offline):
    """群聊 @ 触发：首条带引用、按情绪贴表情、短句合并降频。"""
    llm = MultiLLM([
        "早上好呀今天天气不错嘛。",
        "中午咱们去吃点什么好呢。",
        "下午一起去海边走走吧。",
    ])
    orch, qq = await make_orch(db, tmp_path, llm, vector_offline, adapter_factory=RecAdapter)
    await db.kv_set("qq:group:g1", "0")
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1"),
        sender_id="10001", sender_name="张三",
        segments=[Segment(type=SegmentType.AT, data={"qq": "bot001"}), text_segment("在吗")],
        raw_text="@ 在吗", msg_id="gm-123", mentioned=True,
    )
    await orch.handle_message(msg)
    # 表情：@ 触发 → 贴标到原消息
    assert qq.emoji_taps and qq.emoji_taps[0][0] == "gm-123", f"应贴表情，got {qq.emoji_taps}"
    # 短句合并：3 短句（>8 字逐句推）→ 前 2 句合并一条，第 3 句结尾 flush 一条
    assert len(qq.sent_parts) == 2, f"应合并为 2 条，got {qq.sent_parts}"
    assert len(qq.sent_parts[1]) == 1
    # 群聊首条带引用，后续条不带
    assert any(s.type == SegmentType.REPLY and s.data.get("id") == "gm-123" for s in qq.sent_parts[0]), "首条应带引用"
    assert not any(s.type == SegmentType.REPLY for s in qq.sent_parts[1]), "后续条不带引用"


async def test_action_line_merged_with_main(db, tmp_path, vector_offline):
    """动作描述行（括号）与主句同语义单元，不单独发出刷屏。"""
    llm = MultiLLM(["（微微一愣，轻轻笑了下）\n你说得对，那我们去试试吧。"])
    orch, qq = await make_orch(db, tmp_path, llm, vector_offline, adapter_factory=RecAdapter)
    await db.kv_set("qq:group:g1", "0")
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1"),
        sender_id="10001", sender_name="张三",
        segments=[Segment(type=SegmentType.AT, data={"qq": "bot001"}), text_segment("在吗")],
        raw_text="@ 在吗", msg_id="gm-abc", mentioned=True,
    )
    await orch.handle_message(msg)
    assert len(qq.sent) == 1, f"动作与主句应合并为一条，got {qq.sent}"
    assert "说得对" in qq.sent[0], "合并内容应含主句"
    assert "微微一" in qq.sent[0], "动作描述应并入主句"


class _HistoryAdapter(FakeQQAdapter):
    """带 fetch_history 的桩：返回预置历史，供掉线恢复测试。"""

    def __init__(self, bus, history):
        super().__init__(bus)
        self._history = history

    async def fetch_history(self, channel, limit=50):
        return self._history


async def test_recovery_replies_private_only_when_bot_not_last(db, tmp_path, llm_mock, vector_offline, monkeypatch):
    """掉线恢复：窗口内消息落库；对方说了最后一句才补回；bot 收尾则不回。"""
    import time as _time
    from botheart.config import settings

    monkeypatch.setattr(settings, "recovery_enabled", True)
    monkeypatch.setattr(settings, "recovery_min_gap_s", 0)
    monkeypatch.setattr(settings, "recovery_settle_s", 0.0)
    monkeypatch.setattr(settings, "rate_cool_down_s", 0.0)

    def hist(last_is_bot: bool):
        base = [
            ChatMessage(
                platform=Platform.QQ,
                channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="20001"),
                sender_id="20001", sender_name="王五",
                segments=[text_segment("掉线期间的消息")], raw_text="掉线期间的消息",
                msg_id="m-rec-1", timestamp=_time.time() - 60,
            ),
        ]
        if last_is_bot:
            base.append(ChatMessage(
                platform=Platform.QQ,
                channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="20001"),
                sender_id="bot001", sender_name="小芯",
                segments=[text_segment("（已回）")], raw_text="（已回）",
                msg_id="m-rec-2", timestamp=_time.time() - 30, is_self=True,
            ))
        return base

    # 场景一：对方说了最后一句 → 落库 + 补回
    orch, qq = await make_orch(
        db, tmp_path, llm_mock, vector_offline,
        adapter_factory=lambda bus: _HistoryAdapter(bus, hist(last_is_bot=False)),
    )
    await db.kv_set("qq:private:20001", "0")
    await db.execute(
        "INSERT INTO channels(key, platform, channel_type, channel_id, last_active) VALUES(?,?,?,?,?)",
        ("qq:private:20001", "qq", "private", "20001", _time.time() - 120),
    )
    orch._disconnected_at["qq"] = _time.time() - 120
    await orch._on_adapter_connected({"platform": "qq"})
    assert orch._recovery_task is not None
    await orch._recovery_task
    rows = await db.query("SELECT COUNT(*) AS c FROM messages WHERE channel_key='qq:private:20001' AND role='user'")
    assert rows[0]["c"] >= 1, "窗口内消息应落库"
    assert len(qq.sent) == 1, "对方收尾应补回一句"

    # 场景二：bot 已说最后一句 → 只落库不回
    db2 = db  # 同库不同通道
    orch2, qq2 = await make_orch(
        db, tmp_path, llm_mock, vector_offline,
        adapter_factory=lambda bus: _HistoryAdapter(bus, hist(last_is_bot=True)),
    )
    await db.execute(
        "INSERT INTO channels(key, platform, channel_type, channel_id, last_active) VALUES(?,?,?,?,?)",
        ("qq:private:20002", "qq", "private", "20002", _time.time() - 120),
    )
    orch2._disconnected_at["qq"] = _time.time() - 120
    await orch2._on_adapter_connected({"platform": "qq"})
    await orch2._recovery_task
    assert len(qq2.sent) == 0, "bot 收尾的通道不应补回"


async def test_chat_permission_default_denied(db, tmp_path, llm_mock, vector_offline):
    """会话权限默认禁止：QQ 会话无 kv 记录 → 消息落库但 bot 不回复。"""
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="30001"),
        sender_id="30001", sender_name="李四",
        segments=[text_segment("在吗")], raw_text="在吗",
    )
    await orch.handle_message(msg)
    assert qq.sent == [], "无 kv 记录（默认禁止）不应回复"
    rows = await db.query("SELECT COUNT(*) AS c FROM messages WHERE channel_key='qq:private:30001' AND role='user'")
    assert rows[0]["c"] == 1, "消息应已落库"


async def test_chat_permission_allowed_replies(db, tmp_path, llm_mock, vector_offline):
    """kv 存 "0"（允许）→ 正常回复。"""
    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    await db.kv_set("qq:private:30002", "0")
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="30002"),
        sender_id="30002", sender_name="王五",
        segments=[text_segment("在吗")], raw_text="在吗",
    )
    await orch.handle_message(msg)
    assert len(qq.sent) == 1, "允许的会话应正常回复"


async def test_chat_permission_denied_poke_silent(db, tmp_path, llm_mock, vector_offline):
    """被禁会话戳一戳也不回复（闸门在 poke 分支之前）。"""
    from botheart.schemas.message import text_segment

    orch, qq = await make_orch(db, tmp_path, llm_mock, vector_offline)
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="30003"),
        sender_id="30003", sender_name="赵六",
        trigger="poke",
        segments=[text_segment("[戳一戳]")], raw_text="[戳一戳]",
    )
    await orch.handle_message(msg)
    assert qq.sent == [], "被禁会话戳一戳不应回复"
    rows = await db.query("SELECT COUNT(*) AS c FROM messages WHERE channel_key='qq:private:30003'")
    assert rows[0]["c"] == 1, "戳一戳也应落库"


async def test_growth_switch_off_stops_injection_then_resumes(
    db, tmp_path, vector_offline, monkeypatch
):
    """运行时开关：关闭后回复提示词不含成长段，打开后立即恢复（不需重启）。"""
    from botheart.config import settings

    _no_wait(monkeypatch)
    llm = GrowthProbeLLM()
    orch, qq = await make_orch(db, tmp_path, llm, vector_offline, growth=GrowthService(db, llm))
    person_a = await orch.identity.resolve(Platform.QQ, "10001", "小明")
    await add_active_trait(db, person_id=person_a.id, channel_key="qq:private:10001")
    await db.kv_set("qq:private:10001", "0")

    monkeypatch.setattr(settings, "growth_enabled", False)
    await orch.handle_message(_private_msg("10001", "在吗"))
    system = llm.calls[-1][0]["content"]
    assert "# 成长倾向" not in system and llm.without == qq.sent[-1]

    await db.kv_set("qq:private:10001", "0")
    monkeypatch.setattr(settings, "growth_enabled", True)
    await orch.handle_message(_private_msg("10001", "在吗"))
    system = llm.calls[-1][0]["content"]
    assert "# 成长倾向" in system and "- 我好像越来越喜欢爵士乐" in system
    assert llm.with_trait == qq.sent[-1]
