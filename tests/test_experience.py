"""经历账本测试：幂等摄取、可见范围、撤回语义与 episode 边界。"""
import time
from types import SimpleNamespace

import aiosqlite
import pytest

from botheart.core.db import DB
from botheart.memory.experience import ExperienceStore
from botheart.schemas.growth import ExperienceActor, GrowthContext
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    OutgoingMessage,
    Platform,
    extract_text,
    text_segment,
)

PRIVATE = "qq:private:u1"  # u1 与 bot 的私聊
GROUP = "qq:group:g1"


async def bind(db, person_id="p1", external_id="u1", platform="qq"):
    await db.execute(
        "INSERT INTO bindings(platform, external_id, person_id, name, is_owner) VALUES (?,?,?,?,0)",
        (platform, external_id, person_id, "小明"),
    )


async def add_message(
    db,
    msg_id,
    *,
    channel_key=PRIVATE,
    role="user",
    content=None,
    sender_id="u1",
    ts=1000.0,
    platform_msg_id="",
    archived=0,
):
    await db.execute(
        "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name,"
        " segments_json, ts, platform_msg_id, archived) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            msg_id,
            channel_key,
            role,
            content if content is not None else f"内容{msg_id}",
            sender_id,
            "小明",
            "[]",
            ts,
            platform_msg_id,
            archived,
        ),
    )


async def test_same_ts_messages_all_captured(db):
    """相同 ts 的不同消息都必须被摄取（稳定排序不能靠 ts 唯一）。"""
    await bind(db)
    await add_message(db, "m1", ts=1000.0)
    await add_message(db, "m2", ts=1000.0)
    store = ExperienceStore(db)
    assert await store.capture_messages() == 2
    experiences = await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE))
    assert {e.content for e in experiences} == {"内容m1", "内容m2"}
    assert len({e.id for e in experiences}) == 2


async def test_capture_paginates_remaining_messages(db):
    """单轮超过 limit 的剩余消息在下轮继续摄取。"""
    await bind(db)
    for i in range(150):
        await add_message(db, f"m{i:03d}", ts=1000.0 + i)
    store = ExperienceStore(db)
    assert await store.capture_messages(limit=100) == 100
    assert await store.capture_messages(limit=100) == 50
    assert await store.capture_messages(limit=100) == 0
    assert len(await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE), limit=500)) == 150


async def test_capture_is_idempotent_and_reuses_episodes(db):
    """重复摄取不重建经历，episode 归属保持稳定。"""
    await bind(db)
    await add_message(db, "m1", ts=1000.0)
    await add_message(db, "m2", ts=1100.0)
    store = ExperienceStore(db)
    assert await store.capture_messages() == 2
    before = [(e.id, e.episode_id, e.source_key) for e in await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE))]
    assert await store.capture_messages() == 0
    after = [(e.id, e.episode_id, e.source_key) for e in await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE))]
    assert after == before
    assert after[0][2] == "msg:m1"


async def test_self_actor_kept_separate_from_user_fact(db):
    """assistant 回复记为 self 角色，且经历不写入 memories（不进对方画像）。"""
    await bind(db)
    await add_message(db, "u1msg", role="user", ts=1000.0)
    await add_message(db, "a1msg", role="assistant", content="我在", ts=1001.0)
    store = ExperienceStore(db)
    assert await store.capture_messages() == 2
    by_content = {e.content: e for e in await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE))}
    assert by_content["内容u1msg"].actor == ExperienceActor.USER
    assert by_content["我在"].actor == ExperienceActor.SELF
    assert await db.query_one("SELECT COUNT(*) AS c FROM memories") == {"c": 0}


async def test_archived_message_still_evidence(db):
    """压缩归档（archived=1、recalled_at=0）不撤证。"""
    await bind(db)
    await add_message(db, "m1", ts=1000.0, archived=1)
    store = ExperienceStore(db)
    assert await store.capture_messages() == 1
    assert len(await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE))) == 1


async def test_recall_removes_evidence_immediately(db):
    """撤回 recalled_at>0 立即不可见，并幂等返回影响数量。"""
    await bind(db)
    await add_message(db, "m1", ts=1000.0, platform_msg_id="pm1")
    store = ExperienceStore(db)
    assert await store.capture_messages() == 1
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    assert len(await store.visible(ctx)) == 1
    assert await store.recall_messages(PRIVATE, "pm1") == 1
    assert [e for e in await store.visible(ctx) if e.actor == ExperienceActor.SELF] == []
    assert await store.recall_messages(PRIVATE, "pm1") == 0
    row = await db.query_one("SELECT invalidated_at FROM experiences")
    assert row["invalidated_at"] > 0
    msg = await db.query_one("SELECT recalled_at FROM messages WHERE id='m1'")
    assert msg["recalled_at"] > 0


async def test_recalled_before_capture_never_visible(db):
    """撤回先于摄取的顺序下，经历也不能成为有效证据。"""
    await bind(db)
    await add_message(db, "m1", ts=1000.0, platform_msg_id="pm1")
    store = ExperienceStore(db)
    assert await store.recall_messages(PRIVATE, "pm1") == 1
    await store.capture_messages()
    assert await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE)) == []


async def test_private_experience_not_visible_in_group(db):
    """群聊上下文看不到私聊来源；换个人也看不到。"""
    await bind(db)
    await add_message(db, "m1", ts=1000.0)
    store = ExperienceStore(db)
    assert await store.capture_messages() == 1
    assert await store.visible(GrowthContext(person_id="p1", channel_key=GROUP)) == []
    assert await store.visible(GrowthContext(person_id="p2", channel_key=PRIVATE)) == []
    assert len(await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE))) == 1


async def test_episode_gap_is_30_minutes(db):
    """同一通道相邻互动 ≤30 分钟同一 episode，>30 分钟新开 episode。"""
    await bind(db)
    t0 = 10_000.0
    await add_message(db, "m1", ts=t0)
    await add_message(db, "m2", ts=t0 + 1800)  # 正好 30 分钟：同一 episode
    await add_message(db, "m3", ts=t0 + 1800 + 1801)  # 超过 30 分钟：新 episode
    await add_message(db, "m4", channel_key=GROUP, sender_id="u2", ts=t0 + 1801)  # 另一通道独立
    store = ExperienceStore(db)
    assert await store.capture_messages() == 4
    rows = {r["content"]: r for r in await db.query("SELECT content, episode_id, channel_key FROM experiences")}
    assert rows["内容m1"]["episode_id"] == rows["内容m2"]["episode_id"]
    assert rows["内容m3"]["episode_id"] != rows["内容m2"]["episode_id"]
    assert rows["内容m4"]["episode_id"] not in (
        rows["内容m1"]["episode_id"],
        rows["内容m3"]["episode_id"],
    )


async def test_restart_reuses_episode_and_recall_state(tmp_path):
    """重开数据库：已存 episode 复用，撤回状态保持，迁移可重复执行。"""
    path = tmp_path / "restart.db"
    db = DB(path)
    await db.init()
    await db.init()  # 幂等迁移
    await bind(db)
    await add_message(db, "m1", ts=1000.0, platform_msg_id="pm1")
    await add_message(db, "m2", ts=1100.0, platform_msg_id="pm2")
    store = ExperienceStore(db)
    assert await store.capture_messages() == 2
    assert await store.recall_messages(PRIVATE, "pm1") == 1
    first = await db.query_one("SELECT episode_id FROM experiences WHERE source_key='msg:m2'")
    await db.close()

    db2 = DB(path)
    await db2.init()
    store2 = ExperienceStore(db2)
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    remaining = await store2.visible(ctx)
    assert [e.content for e in remaining] == ["内容m2"]
    assert remaining[0].episode_id == first["episode_id"]
    # 重启后 30 分钟内的新消息沿用已存 episode
    await add_message(db2, "m3", ts=1200.0)
    assert await store2.capture_messages() == 1
    third = await db2.query_one("SELECT episode_id FROM experiences WHERE source_key='msg:m3'")
    assert third["episode_id"] == first["episode_id"]
    await db2.close()


async def test_legacy_db_migration_idempotent_without_backfill(tmp_path):
    """旧结构库：两次初始化不丢数据，旧 archived 消息不猜测回填，新消息照常登记。"""
    path = tmp_path / "legacy.db"
    async with aiosqlite.connect(path) as conn:
        await conn.executescript(
            "CREATE TABLE messages ("
            " id TEXT PRIMARY KEY, channel_key TEXT NOT NULL, role TEXT NOT NULL,"
            " content TEXT, sender_id TEXT, sender_name TEXT, segments_json TEXT,"
            " ts REAL, platform_msg_id TEXT DEFAULT '', archived INTEGER DEFAULT 0);"
        )
        await conn.execute(
            "INSERT INTO messages(id, channel_key, role, content, ts, archived)"
            " VALUES ('old1', ?, 'user', '压缩掉的老消息', 500.0, 1)",
            (PRIVATE,),
        )
        await conn.commit()

    db = DB(path)
    await db.init()
    await db.init()
    columns = {r["name"] for r in await db.query("PRAGMA table_info(messages)")}
    assert "recalled_at" in columns
    old = await db.query_one("SELECT content, archived, recalled_at FROM messages WHERE id='old1'")
    assert old == {"content": "压缩掉的老消息", "archived": 1, "recalled_at": 0}
    await bind(db)
    store = ExperienceStore(db)
    # 旧消息无法区分压缩与撤回：不回填成有效证据
    assert await store.capture_messages() == 0
    assert await db.query_one("SELECT COUNT(*) AS c FROM experiences") == {"c": 0}
    await add_message(db, "new1", ts=2000.0)
    assert await store.capture_messages() == 1
    await db.close()

    db2 = DB(path)
    await db2.init()
    assert len(await ExperienceStore(db2).visible(GrowthContext(person_id="p1", channel_key=PRIVATE))) == 1
    await db2.close()


async def test_platform_recall_event_marks_archived_message(db):
    """平台撤回事件：已压缩消息也能标 recalled_at，并让经历立即失效。"""
    from botheart.agent.orchestrator import AgentOrchestrator

    await bind(db)
    await add_message(db, "m1", ts=1000.0, platform_msg_id="pm1", archived=1)
    store = ExperienceStore(db)
    assert await store.capture_messages() == 1
    orch = AgentOrchestrator(None, db, None, None, None, None, None, None, None, None, None, None, None)
    await orch._on_message_recalled({"message_id": "pm1"})
    msg = await db.query_one("SELECT archived, recalled_at FROM messages WHERE id='m1'")
    assert msg["archived"] == 1
    assert msg["recalled_at"] > 0
    assert await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE)) == []


async def test_late_messages_below_boundary_are_captured(tmp_path):
    """迁移后时间戳更小的晚到消息仍会被摄取；迁移前旧消息不回填；同 ts 不重不漏。"""
    path = tmp_path / "late.db"
    async with aiosqlite.connect(path) as conn:
        await conn.executescript(
            "CREATE TABLE messages ("
            " id TEXT PRIMARY KEY, channel_key TEXT NOT NULL, role TEXT NOT NULL,"
            " content TEXT, sender_id TEXT, sender_name TEXT, segments_json TEXT,"
            " ts REAL, platform_msg_id TEXT DEFAULT '', archived INTEGER DEFAULT 0);"
        )
        await conn.execute(
            "INSERT INTO messages(id, channel_key, role, content, ts, archived)"
            " VALUES ('old1', ?, 'user', '迁移前的老消息', 1000.0, 1)",
            (PRIVATE,),
        )
        await conn.commit()

    db = DB(path)
    await db.init()
    await db.init()
    await bind(db)
    cursor = await db.kv_get("experience_boundary")
    assert cursor is not None and '"ts": 1000.0' in cursor and '"id": "old1"' in cursor
    # 时钟回拨/补推/导入旧数据：迁移后写入的三条都要摄取
    await add_message(db, "late999", ts=999.0)
    await add_message(db, "same1000", ts=1000.0)
    await add_message(db, "next1001", ts=1001.0)
    store = ExperienceStore(db)
    assert await store.capture_messages() == 3
    contents = {e.content for e in await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE))}
    assert contents == {"内容late999", "内容same1000", "内容next1001"}
    assert "迁移前的老消息" not in contents
    # 重复摄取不重建
    assert await store.capture_messages() == 0
    await db.close()


class _IdAdapter:
    """记录发送内容，并按可选开关返回平台消息 id。"""

    platform = Platform.QQ

    def __init__(self, with_id=True):
        self.with_id = with_id
        self.sent: list[str] = []
        self.n = 0

    async def get_profile(self):
        return SimpleNamespace(connected=True, bot_id="bot001", bot_name="心")

    async def send(self, channel, segments):
        self.n += 1
        self.sent.append(extract_text(segments))
        msg_id = f"bot-{self.n}" if self.with_id else ""
        return OutgoingMessage(channel=channel, segments=segments, group_msg_id=msg_id)


class _EmotionStub:
    async def observe(self, text, is_user=True):
        return None


def _bare_orchestrator(db, adapter):
    """只装 _reply_inner/_on_message_recalled 需要的依赖，不启动真实流水线。"""
    from types import SimpleNamespace

    from botheart.agent.orchestrator import AgentOrchestrator
    from botheart.core.bus import EventBus

    persona = SimpleNamespace(get=lambda: SimpleNamespace(name="心", speech_style="温柔"))
    return AgentOrchestrator(
        EventBus(), db, SimpleNamespace(mock=False), persona, _EmotionStub(),
        None, None, None, None, None, None, {Platform.QQ: adapter}, None,
    )


async def _run_reply(orch, monkeypatch):
    from botheart.agent.types import AgentResult
    from botheart.config import settings

    monkeypatch.setattr(settings, "reply_min_interval_s", 0.0)
    monkeypatch.setattr(settings, "reply_split_len", 60)
    monkeypatch.setattr(settings, "max_message_chars", 3000)

    async def fake_generate(msg, person, on_part=None):
        for part in ("第一段" * 10, "第二段" * 10, "第三段" * 10):
            await on_part(part)
        return AgentResult(text="")

    async def noop_compact(channel_key):
        return None

    orch._generate_reply = fake_generate
    orch._safe_compact = noop_compact
    msg = ChatMessage(
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="u1"),
        sender_id="u1",
        sender_name="小明",
        segments=[text_segment("在吗")],
        raw_text="在吗",
    )
    await orch._save_history(msg, "user")
    await orch._reply_inner(msg, None, 0.0, [], False)


async def test_self_reply_platform_ids_make_self_experience_revocable(db, monkeypatch):
    """assistant 落库带上实际发送的平台 id；撤回拆条中的任一条都让 self 经历失效。"""
    await bind(db)
    adapter = _IdAdapter(with_id=True)
    orch = _bare_orchestrator(db, adapter)
    await _run_reply(orch, monkeypatch)
    assert len(adapter.sent) == 2, "回复应拆成两次发送"
    row = await db.query_one("SELECT platform_msg_id FROM messages WHERE role='assistant'")
    assert row["platform_msg_id"] == "bot-1,bot-2"
    store = ExperienceStore(db)
    assert await store.capture_messages() == 2
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    experience = [e for e in await store.visible(ctx) if e.actor == ExperienceActor.SELF][0]
    assert experience.actor == ExperienceActor.SELF
    await orch._on_message_recalled({"message_id": "bot-2"})
    msg = await db.query_one("SELECT recalled_at FROM messages WHERE role='assistant'")
    assert msg["recalled_at"] > 0
    assert [e for e in await store.visible(ctx) if e.actor == ExperienceActor.SELF] == []


async def test_self_reply_without_platform_id_stays_empty(db, monkeypatch):
    """适配器不返回 id 时不假填：该 self 来源无法被平台撤回撤证（已知限制）。"""
    await bind(db)
    orch = _bare_orchestrator(db, _IdAdapter(with_id=False))
    await _run_reply(orch, monkeypatch)
    row = await db.query_one("SELECT platform_msg_id FROM messages WHERE role='assistant'")
    assert row["platform_msg_id"] == ""


# ---------------------------------------------------------------- 完整互动与行动结果


class _FlakyAdapter:
    """前 fail_at-1 次发送成功，之后抛错：验证部分发送只保留已发部分。"""

    platform = Platform.QQ

    def __init__(self, fail_at: int = 2):
        self.fail_at = fail_at
        self.calls = 0
        self.sent: list[str] = []

    async def get_profile(self):
        return SimpleNamespace(connected=True, bot_id="bot001", bot_name="心")

    async def send(self, channel, segments):
        self.calls += 1
        if self.calls >= self.fail_at:
            raise RuntimeError("平台发送超时")
        self.sent.append(extract_text(segments))
        return OutgoingMessage(channel=channel, segments=segments, group_msg_id=f"bot-{self.calls}")


class _Plugins:
    """工具桩：按名字返回固定文本/结果，sensitive 集合内的工具走审批。"""

    def __init__(self, results=None, sensitive=()):
        self.results = results or {}
        self.sensitive = set(sensitive)
        self.calls: list[str] = []

    def requires_approval(self, name):
        return name in self.sensitive

    async def _is_owner(self, msg):
        return False

    async def invoke_tool(self, name, arguments_json, msg=None, *, channel_key=None):
        self.calls.append(name)
        return self.results.get(name, f"{name} 已执行")


class _Approval:
    def __init__(self, reply="[审批中] 该操作需要主人批准（审批号 ap_1）"):
        self.reply = reply
        self.requests: list[str] = []

    async def request(self, tool_name, args, channel, requester_id, requester_name, *, reason='', requester_is_owner=False, **kwargs):
        self.requests.append(tool_name)
        return self.reply


def _action_orchestrator(db, *, adapter=None, plugins=None, sandbox=None, approval=None, llm=None):
    """构造只带行动登记依赖的编排器（不启动流水线）。"""
    from types import SimpleNamespace

    from botheart.agent.orchestrator import AgentOrchestrator
    from botheart.core.bus import EventBus

    adapters = {}
    if adapter is not None:
        adapters[Platform.QQ] = adapter
    return AgentOrchestrator(
        EventBus(),
        db,
        llm or SimpleNamespace(mock=False),
        None,
        _EmotionStub(),
        None,
        None,
        None,
        plugins,
        sandbox or SimpleNamespace(available=True, network_enabled=False),
        None,
        adapters,
        approval,
    )


def _private_msg(msg_id="m-user", text="在吗"):
    return ChatMessage(
        id=msg_id,
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="u1"),
        sender_id="u1",
        sender_name="小明",
        segments=[text_segment(text)],
        raw_text=text,
    )


async def _reply_with_parts(orch, monkeypatch, parts):
    from botheart.agent.types import AgentResult
    from botheart.config import settings

    monkeypatch.setattr(settings, "reply_min_interval_s", 0.0)
    monkeypatch.setattr(settings, "reply_split_len", 60)
    monkeypatch.setattr(settings, "max_message_chars", 3000)

    async def fake_generate(msg, person, on_part=None):
        for part in parts:
            await on_part(part)
        return AgentResult(text="")

    async def noop_compact(channel_key):
        return None

    orch._generate_reply = fake_generate
    orch._safe_compact = noop_compact
    msg = _private_msg()
    await orch._save_history(msg, "user")
    await orch._reply_inner(msg, None, 0.0, [], False)


async def test_consolidation_captures_both_sides_before_memory_selection(db, llm_mock, vector_offline):
    """用户“嗯”和心“我在”都进经历；长期记忆仍只留高价值用户消息，不掺 assistant 原话。"""
    from botheart.memory import MemoryConsolidator, MemoryStore

    await bind(db)
    await db.kv_set(PRIVATE, "0")
    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    t0 = time.time()
    await add_message(db, "u-low", role="user", content="嗯", ts=t0)
    await add_message(db, "a-reply", role="assistant", content="我在", ts=t0 + 1, sender_id="bot001")
    high = "记住，我下周三要去杭州出差，别忘了提醒我带伞"
    await add_message(db, "u-high", role="user", content=high, ts=t0 + 2)

    stats = await con.run_consolidation()
    assert stats["experiences"] == 3

    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    experiences = await ExperienceStore(db).visible(ctx)
    assert {(e.actor, e.content) for e in experiences} == {
        (ExperienceActor.USER, "嗯"),
        (ExperienceActor.SELF, "我在"),
        (ExperienceActor.USER, high),
    }

    memories = await db.query("SELECT person_id, content FROM memories")
    contents = {m["content"] for m in memories}
    assert "我在" not in contents, "assistant 回复不能写成用户事实"
    assert "嗯" not in contents, "低重要性消息仍按 0.35 阈值跳过"
    assert any("杭州" in c for c in contents), "高价值用户消息仍按阈值精选进长期记忆"
    assert {m["person_id"] for m in memories} == {"p1"}


async def test_consolidation_is_idempotent_for_experiences(db, llm_mock, vector_offline):
    """同一批消息重复固化不重建经历（source_key 唯一）。"""
    from botheart.memory import MemoryConsolidator, MemoryStore

    await bind(db)
    con = MemoryConsolidator(db, MemoryStore(db, vector_offline), llm_mock)
    await add_message(db, "u1msg", role="user", content="今天好累", ts=1000.0)
    assert (await con.run_consolidation())["experiences"] == 1
    assert (await con.run_consolidation())["experiences"] == 0
    assert await db.query_one("SELECT COUNT(*) AS c FROM experiences") == {"c": 1}


async def test_reply_experience_matches_adapter_received_text(db, monkeypatch):
    """普通回复：经历内容与适配器实际收到的文本完全一致（生成但没发的部分不算说过）。"""
    await bind(db)
    adapter = _IdAdapter(with_id=True)
    orch = _bare_orchestrator(db, adapter)
    await _reply_with_parts(orch, monkeypatch, ("第一段" * 10, "第二段" * 10))
    received = "".join(adapter.sent)
    store = ExperienceStore(db)
    assert await store.capture_messages() == 2
    experience = [e for e in await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE)) if e.actor == ExperienceActor.SELF][0]
    assert experience.actor == ExperienceActor.SELF
    assert experience.content == received
    assert experience.outcome == "", "对话经历没有行动结果"


async def test_partial_send_keeps_only_sent_part(db, monkeypatch):
    """部分发送：只保存已发出的片段，并把这次发送失败登记为行动结局。"""
    await bind(db)
    adapter = _FlakyAdapter(fail_at=2)
    orch = _bare_orchestrator(db, adapter)
    await _reply_with_parts(orch, monkeypatch, ("第一段" * 10, "第二段" * 10, "第三段" * 10))
    assert len(adapter.sent) == 1
    row = await db.query_one("SELECT content FROM messages WHERE role='assistant'")
    assert row["content"] == adapter.sent[0]
    assert "第三段" not in row["content"]

    await ExperienceStore(db).capture_messages()
    actions = await db.query("SELECT content, outcome FROM experiences WHERE actor='tool'")
    assert len(actions) == 1
    assert actions[0]["outcome"] == "failed"
    assert "send_message" in actions[0]["content"]


async def test_unsent_reply_is_not_recorded_as_said(db, monkeypatch):
    """没有可用适配器：生成内容不落 assistant 历史，也不成为“心说过的话”。"""
    await bind(db)
    orch = _action_orchestrator(db)
    await _reply_with_parts(orch, monkeypatch, ("第一段" * 10, "第二段" * 10))
    assert await db.query_one("SELECT COUNT(*) AS c FROM messages WHERE role='assistant'") == {"c": 0}
    actions = await db.query("SELECT outcome, content FROM experiences")
    assert len(actions) == 1
    assert actions[0]["outcome"] == "failed"


async def test_tool_action_outcomes_and_idempotency(db):
    """工具成功/失败按真实返回登记；同一调用重复登记不产生第二份证据。"""
    await bind(db)
    plugins = _Plugins(
        {
            "good_tool": "结果：已写入日历",
            "bad_tool": "工具执行出错：权限不足",
        }
    )
    orch = _action_orchestrator(db, plugins=plugins)
    msg = _private_msg()
    await orch._save_history(msg, "user")
    assert await orch._exec_tool("good_tool", "{}", msg, "call-1") == "结果：已写入日历"
    await orch._exec_tool("good_tool", "{}", msg, "call-1")  # 同一工具调用被重复登记
    await orch._exec_tool("bad_tool", "{}", msg, "call-2")

    rows = await db.query(
        "SELECT source_key, actor, outcome, content FROM experiences ORDER BY source_key"
    )
    assert [r["source_key"] for r in rows] == ["tool:m-user:call-1", "tool:m-user:call-2"]
    assert [r["outcome"] for r in rows] == ["succeeded", "failed"]
    assert {r["actor"] for r in rows} == {ExperienceActor.TOOL.value}
    assert rows[0]["content"].startswith("good_tool")
    assert await orch.experience.visible(GrowthContext(person_id="p1", channel_key=PRIVATE)) != []


async def test_tool_action_redacts_credentials(db):
    """工具返回内容里的认证头/密钥不落库。"""
    await bind(db)
    plugins = _Plugins(
        {"cred_tool": '调用完成 Authorization: Bearer abcdef1234567890 api_key="sk-live-123456789012345"'}
    )
    orch = _action_orchestrator(db, plugins=plugins)
    msg = _private_msg()
    await orch._save_history(msg, "user")
    await orch._exec_tool("cred_tool", '{"api_key":"sk-live-abcdefghijklmnop"}', msg)
    row = await db.query_one("SELECT content FROM experiences WHERE actor='tool'")
    assert "abcdef1234567890" not in row["content"]
    assert "sk-live-abcdefghijklmnop" not in row["content"]
    assert "***" in row["content"]


async def test_pending_approval_and_denied_actions(db):
    """待审批不登记；能力缺失/护栏拒绝登记 denied。"""
    await bind(db)
    approval = _Approval()
    orch = _action_orchestrator(
        db,
        plugins=_Plugins(sensitive={"danger"}),
        sandbox=SimpleNamespace(available=False, network_enabled=False),
        approval=approval,
    )
    msg = _private_msg()
    await orch._save_history(msg, "user")
    reply = await orch._exec_tool("danger", '{"x": 1}', msg)
    assert "审批中" in reply
    assert await db.query_one("SELECT COUNT(*) AS c FROM experiences") == {"c": 0}

    refusal = await orch._exec_tool("sandbox_exec", '{"code":"print(1)"}', msg, "call-s")
    assert "拒绝" in refusal
    row = await db.query_one("SELECT outcome, source_key FROM experiences")
    assert row == {"outcome": "denied", "source_key": "tool:m-user:call-s"}

    orch.plugins = _Plugins()
    from botheart.guardrails import GuardrailBlocked

    async def blocked(name, arguments_json, msg=None):
        raise GuardrailBlocked("对外 API 请求已暂停")

    orch.plugins.invoke_tool = blocked
    with pytest.raises(GuardrailBlocked):
        await orch._exec_tool("web_tool", "{}", msg, "call-g")
    rows = await db.query("SELECT outcome FROM experiences ORDER BY occurred_at")
    assert [r["outcome"] for r in rows] == ["denied", "denied"]


async def test_approval_decision_records_real_outcome(db):
    """审批拒绝登记 denied；批准后执行成功/失败分别登记 succeeded/failed。"""
    await bind(db)
    await db.kv_set(PRIVATE, '0')
    approval, orch = _decision_orchestrator(
        db, plugins=_Plugins({'fail_tool': '工具执行出错：服务不可用', 'good_tool': '已执行'}),
    )
    channel = _private_msg().channel
    expected = {}
    for name, decision, outcome in [
        ('danger', 'reject', 'denied'), ('fail_tool', 'approve', 'failed'), ('good_tool', 'approve', 'succeeded'),
    ]:
        await approval.request(name, {}, channel, 'u1', '小明')
        item, = await approval.list('pending')
        expected[f"approval:{item['id']}"] = outcome
        assert await approval.decide(item['id'], decision, 'owner')
    rows = await db.query("SELECT source_key, outcome FROM experiences ORDER BY source_key")
    assert {row['source_key']: row['outcome'] for row in rows} == expected
    assert not await approval.decide(item['id'], 'approve', 'owner')
    assert orch.plugins.calls == ['fail_tool', 'good_tool']
    assert await db.query_one("SELECT COUNT(*) AS c FROM experiences") == {"c": 3}


def _decision_orchestrator(db, *, plugins, sandbox=None):
    from botheart.core.approval import ApprovalService
    from botheart.core.bus import EVENT_APPROVAL_DECIDED, EVENT_APPROVAL_RESULT

    orch = _action_orchestrator(db, adapter=_IdAdapter(with_id=True), plugins=plugins, sandbox=sandbox)
    approval = ApprovalService(db, orch.bus)
    orch.approval = approval
    orch.bus.subscribe(EVENT_APPROVAL_DECIDED, orch._on_approval_decided)
    orch.bus.subscribe(EVENT_APPROVAL_RESULT, orch._on_approval_result)
    return approval, orch


class _ProactiveLLM:
    """主动对话桩：非 mock，chat 返回固定文本。"""

    mock = False

    async def chat(self, messages, model=None, temperature=None, session_id=None):
        import json
        return json.dumps(
            {"contact": True, "reason": "分享晚霞", "text": "今天的晚霞很好看，你那边呢", "thread_id": ""},
            ensure_ascii=False,
        )


async def test_proactive_message_experience_matches_sent_text(db):
    """主动回复沿同样路径登记：经历内容 = 适配器实际收到的文本。"""
    from types import SimpleNamespace

    await bind(db)
    adapter = _IdAdapter(with_id=True)
    orch = _action_orchestrator(db, adapter=adapter, llm=_ProactiveLLM())
    async def _is_owner(*args, **kwargs):
        return True

    orch.identity = SimpleNamespace(is_owner=_is_owner)
    orch.persona = SimpleNamespace(
        get=lambda: SimpleNamespace(name="心", speech_style="温柔"),
        build_system_prompt=lambda *args, **kwargs: "sys",
    )
    orch.emotion = SimpleNamespace(get_state=lambda *args, **kwargs: None)
    orch.recall_svc = SimpleNamespace(recall=_empty_recall)
    await orch.workbench.initialize()
    await orch.autobiography.initialize()
    await add_message(db, "m-prev", role="user", content="今天天气不错", ts=time.time() - 600)
    await db.kv_set(PRIVATE, "0")
    person = SimpleNamespace(id="p1", name="小明")
    channel = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="u1")

    assert await orch.proactive_message(person, channel) is True
    assert adapter.sent == ["今天的晚霞很好看，你那边呢"]
    store = ExperienceStore(db)
    assert await store.capture_messages() == 2
    experience = [e for e in await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE)) if e.actor == ExperienceActor.SELF][0]
    assert experience.actor == ExperienceActor.SELF
    assert experience.content == adapter.sent[0]


async def _empty_recall(*args, **kwargs):
    return []


async def test_proactive_send_failure_not_recorded_as_said(db):
    """主动消息发送失败：不落 assistant 历史，登记一条 failed 行动。"""
    from types import SimpleNamespace

    await bind(db)
    orch = _action_orchestrator(db, adapter=_FlakyAdapter(fail_at=1), llm=_ProactiveLLM())
    async def _is_owner(*args, **kwargs):
        return True

    orch.identity = SimpleNamespace(is_owner=_is_owner)
    orch.persona = SimpleNamespace(
        get=lambda: SimpleNamespace(name="心", speech_style="温柔"),
        build_system_prompt=lambda *args, **kwargs: "sys",
    )
    orch.emotion = SimpleNamespace(get_state=lambda *args, **kwargs: None)
    orch.recall_svc = SimpleNamespace(recall=_empty_recall)
    await orch.workbench.initialize()
    await orch.autobiography.initialize()
    await add_message(db, "m-prev", role="user", content="今天天气不错", ts=time.time() - 600)
    await db.kv_set(PRIVATE, "0")
    person = SimpleNamespace(id="p1", name="小明")
    channel = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="u1")

    assert await orch.proactive_message(person, channel) is False
    assert await db.query_one("SELECT COUNT(*) AS c FROM messages WHERE role='assistant'") == {"c": 0}
    row = await db.query_one("SELECT outcome, content FROM experiences WHERE actor='tool'")
    assert row["outcome"] == "failed"
    assert "平台发送超时" in row["content"]


async def test_record_action_rejects_unknown_outcome(db):
    """行动结局只允许 succeeded/failed/denied。"""
    store = ExperienceStore(db)
    with pytest.raises(ValueError):
        await store.record_action(
            source_key="k1",
            context=GrowthContext(person_id="p1", channel_key=PRIVATE),
            episode_id="",
            name="tool",
            outcome="maybe",
            content="x",
            source_message_ids=[],
        )


async def test_approval_with_lost_capability_records_denied(db):
    """审批通过时沙箱能力已缺失：沙箱从未执行，结局必须是 denied 而不是成功。"""
    await bind(db)
    await db.kv_set(PRIVATE, '0')
    plugins = _Plugins()
    sandbox = SimpleNamespace(available=True, network_enabled=False)
    approval, _ = _decision_orchestrator(db, plugins=plugins, sandbox=sandbox)
    await approval.request('sandbox_exec', {'code': 'print(1)'}, _private_msg().channel, 'u1', '小明')
    item, = await approval.list('pending')
    sandbox.available = False
    assert await approval.decide(item['id'], 'approve', 'owner')
    row = await db.query_one("SELECT outcome, content FROM experiences WHERE actor='tool'")
    assert row["outcome"] == "denied"
    assert "沙箱不可用" in row["content"]
    assert plugins.calls == [], "能力缺失时插件不能被当作工具执行"


async def test_text_reported_failure_keeps_raw_content(db):
    """真实 calculate 缺表达式：账本无法判定文本失败，但原文必须完整保留。"""
    from botheart.core.bus import EventBus
    from botheart.plugins import PluginContext, PluginLoader

    await bind(db)
    bus = EventBus()
    loader = PluginLoader(
        db,
        lambda: PluginContext(
            bus=bus, db=db, llm=SimpleNamespace(mock=False), adapters={}, memory_store=None
        ),
    )
    await loader.load_all()
    orch = _action_orchestrator(db, plugins=loader)
    msg = _private_msg()
    await orch._save_history(msg, "user")
    result = await orch._exec_tool("calculate", '{"expression": ""}', msg)
    assert "缺少表达式" in result
    row = await db.query_one("SELECT content FROM experiences WHERE actor='tool'")
    assert "缺少表达式" in row["content"], "反思路径要能读到失败原文，不能只信 outcome"


# ---- 删除来源与证据失效 ----


async def test_deleted_source_message_is_not_visible(db):
    """来源消息被删除但来源关联残留：经历不再可见（缺失来源按不可注入处理）。"""
    await bind(db)
    await add_message(db, "m1", ts=1000.0)
    store = ExperienceStore(db)
    assert await store.capture_messages() == 1
    await db.execute("DELETE FROM messages WHERE id='m1'")
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    assert [e for e in await store.visible(ctx) if e.actor == ExperienceActor.SELF] == []
    assert await store.visible_episodes(ctx, ["episode-none"]) == []


async def test_forget_messages_clears_private_content_and_sources(db):
    """显式删除请求：消息与经历内容物理清除，来源关联不留悬空行。"""
    await bind(db)
    await add_message(db, "m1", content="这是一段私人的话", ts=1000.0)
    store = ExperienceStore(db)
    assert await store.capture_messages() == 1
    affected = await store.forget_messages(["m1"])
    assert len(affected) == 1
    assert (await db.query("SELECT COUNT(*) AS c FROM messages"))[0]["c"] == 0
    assert (await db.query("SELECT COUNT(*) AS c FROM experiences"))[0]["c"] == 0
    assert (await db.query("SELECT COUNT(*) AS c FROM experience_sources"))[0]["c"] == 0
    assert await store.visible(GrowthContext(person_id="p1", channel_key=PRIVATE)) == []
    # 未知/重复删除是幂等的
    assert await store.forget_messages(["m1"]) == []
