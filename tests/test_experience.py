"""经历账本测试：幂等摄取、可见范围、撤回语义与 episode 边界。"""
import aiosqlite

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
    assert await store.visible(ctx) == []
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

    return AgentOrchestrator(
        EventBus(), db, SimpleNamespace(mock=False), None, _EmotionStub(),
        None, None, None, None, None, None, {Platform.QQ: adapter}, None,
    )


async def _run_reply(orch, monkeypatch):
    from botheart.agent.types import AgentResult
    from botheart.config import settings

    monkeypatch.setattr(settings, "reply_min_interval_s", 0.0)
    monkeypatch.setattr(settings, "reply_split_len", 500)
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
    assert await store.capture_messages() == 1
    ctx = GrowthContext(person_id="p1", channel_key=PRIVATE)
    experience = (await store.visible(ctx))[0]
    assert experience.actor == ExperienceActor.SELF
    await orch._on_message_recalled({"message_id": "bot-2"})
    msg = await db.query_one("SELECT recalled_at FROM messages WHERE role='assistant'")
    assert msg["recalled_at"] > 0
    assert await store.visible(ctx) == []


async def test_self_reply_without_platform_id_stays_empty(db, monkeypatch):
    """适配器不返回 id 时不假填：该 self 来源无法被平台撤回撤证（已知限制）。"""
    await bind(db)
    orch = _bare_orchestrator(db, _IdAdapter(with_id=False))
    await _run_reply(orch, monkeypatch)
    row = await db.query_one("SELECT platform_msg_id FROM messages WHERE role='assistant'")
    assert row["platform_msg_id"] == ""
