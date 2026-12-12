"""End-to-end regression tests for the 9 approved architecture & security improvements.

Covers backend items:
- #37 (P0): PersonaRevisionService YAML + DB transactional atomicity & rollback
- #11 (P1): Cross-platform Companion paired-owner authorization & approval reconstruction
- #41 (P1): Burst coalescing per-message persistence & individual recall handling
- #42 (P1): Dual-channel growth read merge with per-channel evidence isolation
- R2-13 (P1): Qdrant empty-collection rebuild detection & bounded backfill reset
- #33 (P1): Explicit manual_sleep surviving brief screen-on until manual_wake / next cycle
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from botheart.agent.dispatcher import _merge_burst
from botheart.agent.growth import GrowthService
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.persona import PersonaManager
from botheart.agent.persona_revisions import (
    PersonaRevisionConflict,
    PersonaRevisionService,
    card_yaml,
)
from botheart.core.db import DB
from botheart.core.bus import EventBus
from botheart.identity.bedtime_presence import (
    read_bedtime_presence,
    record_bedtime_presence,
    should_suppress_bedtime_reminder,
)
from botheart.identity.companion import CompanionDevices
from botheart.identity.resolver import IdentityResolver
from botheart.memory.store import MemoryStore
from botheart.plugins.loader import PluginLoader
from botheart.schemas.growth import GrowthContext
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    ChatMessage,
    Platform,
    text_segment,
)
from botheart.schemas.persona import PersonaCard

CST = timezone(timedelta(hours=8))


def _ts(year: int, month: int, day: int, hour: int, minute: int) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=CST).timestamp()


# ---- #37: PersonaRevisionService atomicity, concurrency & rollback ----
@pytest.mark.asyncio
async def test_persona_revision_decide_atomic_rollback_and_concurrency(tmp_path: Path):
    db = DB(tmp_path / "persona.db")
    await db.init()
    try:
        persona_path = tmp_path / "persona.yaml"
        mgr = PersonaManager(persona_path)
        initial = PersonaCard(name="心", background="初始背景")
        await mgr.save(initial)
        original_bytes = persona_path.read_bytes()

        svc = PersonaRevisionService(db, mgr)
        proposed_card = initial.model_copy(update={"background": "修订后的背景"})
        rev = await svc.propose(
            content=card_yaml(proposed_card),
            author="heart",
            note="微调简介",
        )

        # 1) Simulate DB transaction commit failure after YAML save -> file must roll back to original_bytes
        from contextlib import asynccontextmanager

        real_tx = db.transaction

        @asynccontextmanager
        async def failing_commit_tx():
            async with real_tx() as tx:
                yield tx
                raise RuntimeError("disk full on sqlite commit")

        db.transaction = failing_commit_tx
        with pytest.raises(RuntimeError, match="disk full"):
            await svc.decide(
                rev["id"],
                status="approved",
                note="批准",
                expected_revision=rev["revision"],
            )
        db.transaction = real_tx

        assert persona_path.read_bytes() == original_bytes
        loaded_after_rollback = mgr.get()
        assert loaded_after_rollback.background == "初始背景"
        row_after_rollback = await svc.get(rev["id"])
        assert row_after_rollback is not None
        assert row_after_rollback["status"] == "pending"

        # 2) Concurrent approvals on the same pending revision: exactly one succeeds, one raises conflict
        results = await asyncio.gather(
            svc.decide(rev["id"], status="approved", note="approve-1", expected_revision=rev["revision"]),
            svc.decide(rev["id"], status="approved", note="approve-2", expected_revision=rev["revision"]),
            return_exceptions=True,
        )
        ok = [r for r in results if not isinstance(r, Exception)]
        errs = [r for r in results if isinstance(r, Exception)]
        assert len(ok) == 1
        assert len(errs) == 1
        assert isinstance(errs[0], PersonaRevisionConflict)
        assert mgr.get().background == "修订后的背景"
    finally:
        await db.close()


# ---- #11: Cross-platform Companion paired-owner authorization ----
@pytest.mark.asyncio
async def test_companion_paired_owner_authorization_and_revocation(tmp_path: Path):
    db = DB(tmp_path / "companion_owner.db")
    await db.init()
    try:
        identities = IdentityResolver(db)
        await identities.reconcile_owners([("qq", "10001")])
        owner = await identities.resolve(Platform.QQ, "10001", "我")
        assert owner is not None

        devices = CompanionDevices(db)
        code = await devices.issue("qq", "10001")
        token = await devices.redeem(code, label="Xiaomi 15")
        authed = await devices.authenticate(token)
        assert authed is not None
        chan_id = authed["channel_id"]
        person_id = authed["person_id"]

        # Verify authorized_pairing_for_channel succeeds while active
        auth_pair = await devices.authorized_pairing_for_channel(chan_id)
        assert auth_pair is not None
        assert auth_pair["platform"] == "qq"
        assert auth_pair["account"] == "10001"
        assert auth_pair["person_id"] == person_id

        loader = PluginLoader(db=db, ctx_builder=lambda: SimpleNamespace(bus=None, identity=identities))
        paired_qq = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        msg = ChatMessage(
            platform=Platform.COMPANION,
            channel=ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id=chan_id),
            sender_id=chan_id,
            sender_name="我",
            paired_qq=paired_qq,
            segments=[text_segment("你好")],
        )
        assert await loader._is_owner(msg) is True

        # Forged paired_qq on mismatched channel_id MUST be rejected
        forged_msg = ChatMessage(
            platform=Platform.COMPANION,
            channel=ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="p_other"),
            sender_id="p_other",
            sender_name="冒充者",
            paired_qq=paired_qq,
            segments=[text_segment("冒充")],
        )
        assert await loader._is_owner(forged_msg) is False

        # Revoking the companion device immediately revokes owner privilege
        await devices.revoke(token)
        assert await devices.authorized_pairing_for_channel(chan_id) is None
        assert await loader._is_owner(msg) is False
    finally:
        await db.close()


# ---- #41: Burst coalescing per-message persistence & individual recall ----
@pytest.mark.asyncio
async def test_burst_coalescing_persists_individual_messages_and_respects_recall(tmp_path: Path):
    db = DB(tmp_path / "burst.db")
    await db.init()
    try:
        ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        m1 = ChatMessage(
            platform=Platform.QQ,
            channel=ch,
            sender_id="10001",
            sender_name="我",
            msg_id="p1",
            raw_text="第一句",
            segments=[text_segment("第一句")],
        )
        m2 = ChatMessage(
            platform=Platform.QQ,
            channel=ch,
            sender_id="10001",
            sender_name="我",
            msg_id="p2",
            raw_text="第二句",
            segments=[text_segment("第二句")],
        )
        merged = _merge_burst([m1, m2])
        assert len(merged.burst_messages) == 2
        assert [m.msg_id for m in merged.burst_messages] == ["p1", "p2"]

        persona_path = tmp_path / "persona.yaml"
        persona_mgr = PersonaManager(persona_path)
        await persona_mgr.save(PersonaCard(name="心"))
        identities = IdentityResolver(db)
        await identities.reconcile_owners([("qq", "10001")])
        await identities.resolve(Platform.QQ, "10001", "我")

        await db.kv_set(ch.key(), "0")  # 放行该私聊会话

        captured_reply_msgs: list[ChatMessage] = []
        llm = SimpleNamespace(
            chat=AsyncMock(return_value=SimpleNamespace(content="收到第二句", tool_calls=[], usage=None)),
            close=AsyncMock(),
        )
        fake_vec = SimpleNamespace(available=False)
        memory = MemoryStore(db, fake_vec)
        recall_svc = SimpleNamespace(recall=AsyncMock(return_value=[]))
        consolidator = SimpleNamespace(maybe_compress=AsyncMock(), maybe_extract=AsyncMock())
        plugins = SimpleNamespace(
            dispatch=AsyncMock(return_value=None),
            dispatch_message=AsyncMock(return_value=False),
            dispatch_command=AsyncMock(return_value=None),
            collect_tools=lambda *a, **kw: [],
            get_tool_schemas=lambda *a, **kw: [],
        )
        emotion = SimpleNamespace(
            observe=AsyncMock(),
            get=AsyncMock(return_value=SimpleNamespace(mood="平静", valence=0.0, arousal=0.0, note="")),
            prompt_block=AsyncMock(return_value=""),
            on_turn=AsyncMock(),
        )
        orch = AgentOrchestrator(
            bus=EventBus(),
            db=db,
            llm=llm,
            persona_mgr=persona_mgr,
            emotion=emotion,
            memory_store=memory,
            recall_svc=recall_svc,
            consolidator=consolidator,
            plugins=plugins,
            sandbox=None,
            identity=identities,
            adapters={},
            approval=None,
        )

        async def fake_reply(reply_msg: ChatMessage, person):
            captured_reply_msgs.append(reply_msg)
            return True

        orch._reply = fake_reply
        # Pre-mark p1 as recalled before burst admission
        orch._pending_recalls["p1"] = 9999999999.0

        await orch._handle_message_locked(merged)

        rows = await db.query(
            "SELECT id, platform_msg_id, content, recalled_at FROM messages WHERE channel_key=? ORDER BY rowid ASC",
            (ch.key(),),
        )
        user_rows = [r for r in rows if r["platform_msg_id"] in ("p1", "p2")]
        assert len(user_rows) == 2
        by_pid = {r["platform_msg_id"]: r for r in user_rows}
        assert by_pid["p1"]["content"] == "第一句"
        assert (by_pid["p1"]["recalled_at"] or 0) > 0  # p1 marked recalled individually
        assert by_pid["p2"]["content"] == "第二句"
        assert (by_pid["p2"]["recalled_at"] or 0) == 0  # p2 survived intact

        # Reply was triggered for surviving p2 only; recalled "第一句" excluded from burst prompt text
        assert len(captured_reply_msgs) == 1
        assert captured_reply_msgs[0].raw_text == "第二句"
        assert [m.msg_id for m in captured_reply_msgs[0].burst_messages] == ["p2"]
        # Verify _reply_current rejects if any surviving burst message is subsequently recalled
        assert await orch._reply_current(captured_reply_msgs[0]) is True
        await db.execute("UPDATE messages SET recalled_at=? WHERE platform_msg_id='p2'", (999999.0,))
        assert await orch._reply_current(captured_reply_msgs[0]) is False
    finally:
        await db.close()


# ---- #42: Dual-channel growth read merge with per-channel evidence isolation ----
@pytest.mark.asyncio
async def test_growth_dual_channel_merge_preserves_evidence_isolation(tmp_path: Path):
    db = DB(tmp_path / "growth.db")
    await db.init()
    try:
        svc = GrowthService(db, llm=None)
        qq_chan = "qq:private:10001"
        comp_chan = "companion:private:p_1"
        other_chan = "qq:private:99999"

        # Seed valid experiences + active growth traits in each channel
        rows = [
            ("exp_qq", "msg:m_qq", "ep1", "p_owner", qq_chan, "学习时喜欢安静环境", "gi_qq", "学习时喜欢安静环境"),
            ("exp_comp", "msg:m_comp", "ep2", "p_owner", comp_chan, "熬夜后第二天容易头疼", "gi_comp", "熬夜后第二天容易头疼"),
            ("exp_other", "msg:m_other", "ep3", "p_owner", other_chan, "陌生通道不应被并入", "gi_other", "陌生通道不应被并入"),
        ]
        for idx, (exp_id, skey, ep, pid, chan, exp_text, gi_id, gi_text) in enumerate(rows):
            ts = 1000.0 + idx
            await db.execute(
                "INSERT INTO experiences(id, source_key, episode_id, actor, person_id, channel_key, content, outcome, occurred_at, invalidated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,0)",
                (exp_id, skey, ep, "user", pid, chan, exp_text, "", ts),
            )
            await db.execute(
                "INSERT INTO growth_items(id, person_id, channel_key, content, content_key, subject, scope, kind, status, "
                "condition, retired_reason, revision, fingerprint, review_sig, created_at, updated_at) "
                "VALUES(?,?,?,?,?,'other','relation','trait','active','','',1,'fp','',?,?)",
                (gi_id, pid, chan, gi_text, gi_text, ts, ts),
            )
            await db.execute(
                "INSERT INTO growth_evidence(item_id, experience_id, role, revision, fingerprint, added_at) "
                "VALUES(?,?,'support',1,'fp',?)",
                (gi_id, exp_id, ts),
            )

        # Reading from Companion with extra_channels=[qq_chan] merges both owner channels cleanly
        ctx = GrowthContext(person_id="p_owner", channel_key=comp_chan)
        items = await svc.select(ctx, extra_channels=(qq_chan,))
        contents = {it.content for it in items}
        assert "学习时喜欢安静环境" in contents
        assert "熬夜后第二天容易头疼" in contents
        assert "陌生通道不应被并入" not in contents

        # Without extra_channels, only comp_chan is visible
        single = await svc.select(ctx)
        assert {it.content for it in single} == {"熬夜后第二天容易头疼"}
    finally:
        await db.close()


# ---- R2-13: Qdrant empty-collection rebuild detection & bounded backfill ----
@pytest.mark.asyncio
async def test_qdrant_rebuild_resets_stale_embedded_and_backfills(tmp_path: Path):
    db = DB(tmp_path / "qdrant_rebuild.db")
    await db.init()
    try:
        class _FakeVectorStore:
            def __init__(self) -> None:
                self.available = True
                self._recreated = True
                self.points: dict[str, list[float]] = {}

            async def point_count(self) -> int:
                return len(self.points)

            async def embed_fn(self, texts: list[str]) -> list[list[float]]:
                return [[0.1, 0.2, 0.3] for _ in texts]

            async def upsert(self, id: str, vector: list[float], payload: dict) -> bool:
                self.points[id] = vector
                return True

        vec = _FakeVectorStore()
        store = MemoryStore(db, vec)

        # Seed 3 active memories that SQLite falsely believes are already embedded (embedded_at > 0)
        for idx in range(3):
            await db.execute(
                "INSERT INTO memories(id, person_id, kind, content, importance, created_at, last_access_at, embedded_at, status) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (f"mem_{idx}", "global", "semantic", f"重要记忆 {idx}", 0.9 - idx * 0.1, 1000.0 + idx, 1000.0 + idx, 1234.0, "active"),
            )

        # Bounded batch 1 (limit=2): detects Qdrant empty -> resets all 3 stale rows, embeds top 2 by importance
        count1 = await store.backfill_vectors(limit=2)
        assert count1 == 2
        assert set(vec.points.keys()) == {"mem_0", "mem_1"}
        assert vec._recreated is False

        # Bounded batch 2 (limit=2): finishes remaining 1 row even though point_count is now > 0!
        count2 = await store.backfill_vectors(limit=2)
        assert count2 == 1
        assert set(vec.points.keys()) == {"mem_0", "mem_1", "mem_2"}

        # Subsequent call does NOT reset again
        count_again = await store.backfill_vectors(limit=10)
        assert count_again == 0
    finally:
        await db.close()


# ---- #33: Explicit manual_sleep survives brief screen-on until manual_wake / next cycle ----
@pytest.mark.asyncio
async def test_manual_sleep_survives_brief_screen_on_until_manual_wake_or_next_cycle(tmp_path: Path):
    db = DB(tmp_path / "manual_sleep.db")
    await db.init()
    try:
        ch = "qq:private:10001"
        r_0020 = {"origin": "", "kind": "recurring", "time_of_day": "00:20", "content": "00:20 了，放下手机躺下"}
        r_next = {"origin": "", "kind": "recurring", "time_of_day": "23:50", "content": "睡了，放下手机躺下"}

        # 1) User clicks "我准备睡了" (manual_sleep=True) at 23:40
        state = await record_bedtime_presence(
            db, ch, enabled=True, in_use=False,
            screen_off_since=_ts(2026, 12, 10, 23, 25),
            bedtime_start_min=23 * 60, bedtime_end_min=2 * 60,
            manual_sleep=True,
            now=_ts(2026, 12, 10, 23, 40),
        )
        assert state["manual_sleep_cycle"] == "2026-12-10"
        assert state["asleep_cycle"] == "2026-12-10"

        # 2) Phone briefly wakes (in_use=True) at 00:05 to check clock -> manual_sleep_cycle MUST persist!
        state2 = await record_bedtime_presence(
            db, ch, enabled=True, in_use=True,
            bedtime_start_min=23 * 60, bedtime_end_min=2 * 60,
            now=_ts(2026, 12, 11, 0, 5),
        )
        assert state2["manual_sleep_cycle"] == "2026-12-10"
        assert state2["asleep_cycle"] == "2026-12-10"
        sup, reason = await should_suppress_bedtime_reminder(db, ch, r_0020, now=_ts(2026, 12, 11, 0, 20))
        assert sup is True
        assert reason == "manual_sleep_confirmed"

        # 3) Explicit manual_wake=True clears manual_sleep_cycle & asleep_cycle immediately
        state3 = await record_bedtime_presence(
            db, ch, enabled=True, in_use=True,
            bedtime_start_min=23 * 60, bedtime_end_min=2 * 60,
            manual_wake=True,
            now=_ts(2026, 12, 11, 0, 25),
        )
        assert state3["manual_sleep_cycle"] is None
        assert state3["asleep_cycle"] is None
        sup_after_wake, reason_after_wake = await should_suppress_bedtime_reminder(db, ch, r_0020, now=_ts(2026, 12, 11, 0, 26))
        assert sup_after_wake is False
        assert reason_after_wake == "phone_in_use"

        # 4) Manual sleep from previous night does NOT suppress next night's bedtime cycle
        await record_bedtime_presence(
            db, ch, enabled=True, in_use=False,
            screen_off_since=_ts(2026, 12, 10, 23, 25),
            bedtime_start_min=23 * 60, bedtime_end_min=2 * 60,
            manual_sleep=True,
            now=_ts(2026, 12, 10, 23, 45),
        )
        saved = await read_bedtime_presence(db, ch)
        assert saved["manual_sleep_cycle"] == "2026-12-10"
        sup_next_night, _ = await should_suppress_bedtime_reminder(db, ch, r_next, now=_ts(2026, 12, 11, 23, 50))
        assert sup_next_night is False
    finally:
        await db.close()
