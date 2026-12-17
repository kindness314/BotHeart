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
            companion_device_id=authed["id"],
            segments=[text_segment("你好")],
        )
        assert await loader._is_owner(msg) is True

        # P2-F03: Missing companion_device_id MUST be rejected even when channel/paired_qq match
        no_dev_msg = msg.model_copy(update={"companion_device_id": ""})
        assert await loader._is_owner(no_dev_msg) is False

        # Forged paired_qq on mismatched channel_id MUST be rejected
        forged_msg = ChatMessage(
            platform=Platform.COMPANION,
            channel=ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="p_other"),
            sender_id="p_other",
            sender_name="冒充者",
            paired_qq=paired_qq,
            companion_device_id=authed["id"],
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

        import time

        orch._reply = fake_reply
        # Pre-mark p1 as recalled before burst admission
        orch._pending_recalls[(ch.key(), "p1")] = time.monotonic()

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

        # 5) P2-07: Manual sleep OUTSIDE window must NOT fabricate screen_off_since for upcoming window
        state_outside = await record_bedtime_presence(
            db, ch, enabled=True, in_use=False,
            screen_off_since=_ts(2026, 12, 11, 22, 0),
            bedtime_start_min=23 * 60, bedtime_end_min=2 * 60,
            manual_sleep=True,
            now=_ts(2026, 12, 11, 22, 20),
        )
        assert state_outside["asleep_cycle"] is None
        assert state_outside["manual_sleep_cycle"] is None
        assert state_outside["screen_off_since"] is None
    finally:
        await db.close()


# ---- P1-02 / P1-03 / P1-04 / P1-05 / P1-06 / P1-07 / P2-04 targeted OMP review regressions ----
@pytest.mark.asyncio
async def test_p1_omp_review_regressions_backend(tmp_path: Path):
    import time
    from contextlib import asynccontextmanager
    from botheart.memory.vector import VectorStore
    from botheart.schemas.memory import MemoryEntry, MemoryKind

    # 1) P1-02: If cancellation happens AFTER SQLite actually committed, YAML MUST NOT be rolled back
    db1 = DB(tmp_path / "p1_02.db")
    await db1.init()
    try:
        persona_path = tmp_path / "persona_p102.yaml"
        mgr = PersonaManager(persona_path)
        initial = PersonaCard(name="心", background="旧版本")
        await mgr.save(initial)
        svc = PersonaRevisionService(db1, mgr)
        proposed = initial.model_copy(update={"background": "新版本已提交"})
        rev = await svc.propose(content=card_yaml(proposed), author="heart", note="测试提交后取消")

        real_tx = db1.transaction

        @asynccontextmanager
        async def cancel_after_commit_tx():
            async with real_tx() as tx:
                yield tx
            # real_tx exited cleanly -> SQLite ALREADY committed! Now simulate cancellation arriving before caller resumes
            raise asyncio.CancelledError()

        db1.transaction = cancel_after_commit_tx
        with pytest.raises(asyncio.CancelledError):
            await svc.decide(rev["id"], status="approved", note="ok", expected_revision=rev["revision"])
        db1.transaction = real_tx

        assert (await svc.get(rev["id"]))["status"] == "approved"
        assert mgr.get().background == "新版本已提交"
    finally:
        await db1.close()

    # 2) P1-03: Multi-device same channel -> revoking originating device A blocks approval even while device B is active
    db2 = DB(tmp_path / "p1_03.db")
    await db2.init()
    try:
        identities = IdentityResolver(db2)
        await identities.reconcile_owners([("qq", "10001")])
        devices = CompanionDevices(db2)
        code_a = await devices.issue("qq", "10001")
        token_a = await devices.redeem(code_a, label="Device A")
        dev_a = await devices.authenticate(token_a)
        code_b = await devices.issue("qq", "10001")
        token_b = await devices.redeem(code_b, label="Device B")
        dev_b = await devices.authenticate(token_b)
        assert dev_a["channel_id"] == dev_b["channel_id"]
        assert dev_a["id"] != dev_b["id"]

        ch = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id=dev_a["channel_id"])
        pq = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        loader = PluginLoader(db=db2, ctx_builder=lambda: SimpleNamespace(bus=None, identity=identities))

        msg_a = ChatMessage(
            platform=Platform.COMPANION, channel=ch, sender_id=ch.channel_id, sender_name="我",
            paired_qq=pq, companion_device_id=dev_a["id"], segments=[text_segment("hi")],
        )
        msg_b = ChatMessage(
            platform=Platform.COMPANION, channel=ch, sender_id=ch.channel_id, sender_name="我",
            paired_qq=pq, companion_device_id=dev_b["id"], segments=[text_segment("hi")],
        )
        assert await loader._is_owner(msg_a) is True
        assert await loader._is_owner(msg_b) is True

        # Revoke ONLY device A; device B stays active
        await devices.revoke(token_a)
        assert await loader._is_owner(msg_a) is False
        assert await loader._is_owner(msg_b) is True

        orch2 = AgentOrchestrator(
            bus=EventBus(), db=db2, llm=None, persona_mgr=None, emotion=None,
            memory_store=None, recall_svc=None, consolidator=None, plugins=loader,
            sandbox=None, identity=identities, adapters={}, approval=None,
        )
        origin_a = {"device_id": dev_a["id"], "paired_platform": "qq", "paired_account": "10001"}
        origin_b = {"device_id": dev_b["id"], "paired_platform": "qq", "paired_account": "10001"}
        assert await orch2._approval_source_allowed(ch, companion_origin=origin_a) is False
        assert await orch2._approval_source_allowed(ch, companion_origin=origin_b) is True
    finally:
        await db2.close()

    # 3) P1-04 & P1-05: Redelivered done message A + recalled B MUST NOT re-activate A; recalled burst blocks _exec_tool
    db3 = DB(tmp_path / "p1_04.db")
    await db3.init()
    try:
        ch3 = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        await db3.kv_set(ch3.key(), "0")
        identities3 = IdentityResolver(db3)
        await identities3.reconcile_owners([("qq", "10001")])
        await identities3.resolve(Platform.QQ, "10001", "我")
        pmgr3 = PersonaManager(tmp_path / "p3.yaml")
        await pmgr3.save(PersonaCard(name="心"))
        orch3 = AgentOrchestrator(
            bus=EventBus(), db=db3, llm=SimpleNamespace(mock=True), persona_mgr=pmgr3,
            emotion=SimpleNamespace(observe=AsyncMock()), memory_store=MemoryStore(db3, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(), plugins=SimpleNamespace(dispatch_message=AsyncMock(return_value=False)),
            sandbox=None, identity=identities3, adapters={}, approval=None,
        )
        # Seed already-completed message A in DB
        m_a = ChatMessage(platform=Platform.QQ, channel=ch3, sender_id="10001", sender_name="我",
                          msg_id="dup_a", raw_text="已处理过", segments=[text_segment("已处理过")])
        row_a = await orch3._admit_inbound(m_a, "done")
        assert row_a["inbound_phase"] == "done"

        m_b = ChatMessage(platform=Platform.QQ, channel=ch3, sender_id="10001", sender_name="我",
                          msg_id="rec_b", raw_text="已撤回", segments=[text_segment("已撤回")])
        orch3._pending_recalls[(ch3.key(), "rec_b")] = time.monotonic()
        replied = []
        orch3._reply = AsyncMock(side_effect=lambda m, p: replied.append(m) or True)
        await orch3._handle_message_locked(_merge_burst([m_a, m_b]))
        assert replied == []  # A MUST NOT be re-activated!

        # P1-05: _exec_tool aborts when any burst message is recalled
        m_live = ChatMessage(platform=Platform.QQ, channel=ch3, sender_id="10001", sender_name="我",
                             msg_id="live_1", raw_text="请执行", segments=[text_segment("请执行")])
        row_live = await orch3._admit_inbound(m_live, "replying")
        m_live_saved = m_live.model_copy(update={"id": row_live["id"]})
        await db3.execute("UPDATE messages SET recalled_at=? WHERE id=?", (time.time(), row_live["id"]))
        tool_res = await orch3._exec_tool("notes", "{}", msg=m_live_saved)
        assert "已撤回" in tool_res
    finally:
        await db3.close()

    # 4) P1-06 & P1-07 & P2-06: New upsert after Qdrant recreate does NOT mask historical backfill; 404 triggers re-init
    db4 = DB(tmp_path / "p1_06.db")
    await db4.init()
    try:
        now_t = time.time()

        class _FakeVecP106:
            def __init__(self) -> None:
                self.available = True
                self._recreated = True
                self._recreated_at = now_t
                self.points: dict[str, list[float]] = {}

            async def point_count(self) -> int | None:
                return len(self.points)

            async def embed_fn(self, texts: list[str]) -> list[list[float]]:
                return [[0.2, 0.3] for _ in texts]

            async def upsert(self, id: str, vector: list[float], payload: dict) -> bool:
                self.points[id] = vector
                return True

        vec4 = _FakeVecP106()
        store4 = MemoryStore(db4, vec4)
        # Historical memory embedded BEFORE recreation
        await db4.execute(
            "INSERT INTO memories(id, person_id, kind, content, importance, created_at, last_access_at, embedded_at, status) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("old_mem", "global", "semantic", "旧历史记忆", 0.9, now_t - 100, now_t - 100, now_t - 50, "active"),
        )
        # Brand new memory arrives BEFORE backfill_vectors runs -> pts becomes 1 (> 0)!
        await store4.add(MemoryEntry(id="new_mem", person_id="global", kind=MemoryKind.SEMANTIC, content="新写入记忆"))
        assert "new_mem" in vec4.points
        # Backfill MUST STILL recover old_mem even though point_count() is already 1!
        recovered = await store4.backfill_vectors(limit=10)
        assert recovered == 1
        assert set(vec4.points.keys()) == {"new_mem", "old_mem"}

        # P1-07: 404 collection deleted resets available=False & _next_retry_at=0.0
        vs = VectorStore(url="http://127.0.0.1:6333", collection="botheart_memories", embed_fn=AsyncMock())
        fake_client = SimpleNamespace(close=AsyncMock())
        vs.client = fake_client
        vs.available = True
        vs._next_retry_at = 999999.0

        class _NotFound404(Exception):
            status_code = 404

        await vs._handle_operation_failure(fake_client, _NotFound404("Collection `botheart_memories` doesn't exist!"))
        assert vs.available is False
        assert vs.client is None
        assert vs._next_retry_at == 0.0
    finally:
        await db4.close()

    # 5) P2-04: Dual-channel growth preserves items with same content but different conditions
    db5 = DB(tmp_path / "p2_04.db")
    await db5.init()
    try:
        gsvc = GrowthService(db5, llm=None)
        for idx, (chan, cond) in enumerate([("qq:private:10001", "学习时"), ("companion:private:p_1", "休息时")]):
            ts = 1000.0 + idx
            await db5.execute(
                "INSERT INTO experiences(id, source_key, episode_id, actor, person_id, channel_key, content, outcome, occurred_at, invalidated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,0)",
                (f"e{idx}", f"msg:m{idx}", f"ep{idx}", "user", "p_owner", chan, "喜欢听纯音乐", "", ts),
            )
            await db5.execute(
                "INSERT INTO growth_items(id, person_id, channel_key, content, content_key, subject, scope, kind, status, "
                "condition, retired_reason, revision, fingerprint, review_sig, created_at, updated_at) "
                "VALUES(?,?,?,?,?,'other','relation','trait','active',?,'',1,'fp','',?,?)",
                (f"g{idx}", "p_owner", chan, "喜欢听纯音乐", "喜欢听纯音乐", cond, ts, ts),
            )
            await db5.execute(
                "INSERT INTO growth_evidence(item_id, experience_id, role, revision, fingerprint, added_at) "
                "VALUES(?,?,'support',1,'fp',?)",
                (f"g{idx}", f"e{idx}", ts),
            )
        selected = await gsvc.select(
            GrowthContext(person_id="p_owner", channel_key="companion:private:p_1"),
            limit=6,
            extra_channels=("qq:private:10001",),
            query_text="学习 音乐",
        )
        assert len(selected) == 2
        assert {it.condition for it in selected} == {"学习时", "休息时"}
        # Exceeds limit (limit=1 < 2): relevance sorts "学习时" first even though it is older!
        top1 = await gsvc.select(
            GrowthContext(person_id="p_owner", channel_key="companion:private:p_1"),
            limit=1,
            extra_channels=("qq:private:10001",),
            query_text="学习 音乐",
        )
        assert len(top1) == 1
        assert top1[0].condition == "学习时"
    finally:
        await db5.close()


# ---- Round 2 OMP P1-R01..P1-R06 deep regression suite ----
@pytest.mark.asyncio
async def test_round2_omp_p1_regressions(tmp_path: Path):
    import time
    from botheart.schemas.memory import MemoryEntry, MemoryKind

    # P1-R01: When DB status check fails (unknown), YAML MUST NOT be rolled back
    db1 = DB(tmp_path / "r2_p1_01.db")
    await db1.init()
    try:
        p_path = tmp_path / "persona_r2.yaml"
        mgr = PersonaManager(p_path)
        init_card = PersonaCard(name="心", background="原版")
        await mgr.save(init_card)
        svc = PersonaRevisionService(db1, mgr)
        rev = await svc.propose(
            content=card_yaml(init_card.model_copy(update={"background": "新版"})),
            author="heart",
            note="r2",
        )
        orig_get = svc.get

        async def flaky_get(rid: str):
            raise RuntimeError("transient db read error")

        # After tx exits with error, _check_committed returns 'unknown' -> keep written YAML, do not blindly clobber
        from contextlib import asynccontextmanager
        real_tx = db1.transaction

        @asynccontextmanager
        async def fail_exit_tx():
            async with real_tx() as tx:
                yield tx
            svc.get = flaky_get
            raise asyncio.CancelledError()

        db1.transaction = fail_exit_tx
        with pytest.raises(asyncio.CancelledError):
            await svc.decide(rev["id"], status="approved", note="ok", expected_revision=rev["revision"])
        db1.transaction = real_tx
        svc.get = orig_get
        assert (await svc.get(rev["id"]))["status"] == "approved"
        assert mgr.get().background == "新版"
    finally:
        await db1.close()

    # P1-R02 & P1-R03: Legacy companion approval without origin is blocked; revoked device blocked on non-owner tool
    db2 = DB(tmp_path / "r2_p1_02.db")
    await db2.init()
    try:
        ident = IdentityResolver(db2)
        await ident.reconcile_owners([("qq", "10001")])
        devs = CompanionDevices(db2)
        tok_a = await devs.redeem(await devs.issue("qq", "10001"), label="A")
        dev_a = await devs.authenticate(tok_a)
        tok_b = await devs.redeem(await devs.issue("qq", "10001"), label="B")
        await devs.authenticate(tok_b)
        ch = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id=dev_a["channel_id"])
        pq = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        orch = AgentOrchestrator(
            bus=EventBus(), db=db2, llm=None, persona_mgr=None, emotion=None,
            memory_store=None, recall_svc=None, consolidator=None,
            plugins=SimpleNamespace(requires_approval=lambda n: False, invoke_tool=AsyncMock(return_value="ok")),
            sandbox=None, identity=ident, adapters={}, approval=None,
        )
        # Missing origin (legacy approval) MUST be blocked for execution even though device B is active
        assert await orch._approval_execution_allowed(ch, companion_origin=None) is False
        assert await orch._approval_execution_allowed(ch, companion_origin={"device_id": "", "paired_platform": "qq", "paired_account": "10001"}) is False

        # Revoke device A -> even non-owner tool call via _exec_tool is rejected immediately
        await devs.revoke(tok_a)
        msg_a = ChatMessage(
            platform=Platform.COMPANION, channel=ch, sender_id=ch.channel_id, sender_name="我",
            paired_qq=pq, companion_device_id=dev_a["id"], segments=[text_segment("设提醒")],
        )
        res = await orch._exec_tool("schedule_reminder", "{}", msg=msg_a)
        assert res.startswith("操作失败：")
        assert orch.plugins.invoke_tool.await_count == 0
    finally:
        await db2.close()

    # P1-R04: Older reply_pending item consumed in a new burst is atomically marked done (never replayed)
    db3 = DB(tmp_path / "r2_p1_04.db")
    await db3.init()
    try:
        ch3 = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        await db3.kv_set(ch3.key(), "0")
        ident3 = IdentityResolver(db3)
        await ident3.reconcile_owners([("qq", "10001")])
        await ident3.resolve(Platform.QQ, "10001", "我")
        pm3 = PersonaManager(tmp_path / "pm3.yaml")
        await pm3.save(PersonaCard(name="心"))
        orch3 = AgentOrchestrator(
            bus=EventBus(), db=db3, llm=SimpleNamespace(mock=True), persona_mgr=pm3,
            emotion=SimpleNamespace(observe=AsyncMock()), memory_store=MemoryStore(db3, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(), plugins=SimpleNamespace(dispatch_message=AsyncMock(return_value=False)),
            sandbox=None, identity=ident3, adapters={}, approval=None,
        )
        m_old = ChatMessage(platform=Platform.QQ, channel=ch3, sender_id="10001", sender_name="我",
                            msg_id="rp_1", raw_text="之前那句", segments=[text_segment("之前那句")])
        row_old = await orch3._admit_inbound(m_old, "reply_pending")
        m_new = ChatMessage(platform=Platform.QQ, channel=ch3, sender_id="10001", sender_name="我",
                            msg_id="rp_2", raw_text="补充一句", segments=[text_segment("补充一句")])
        orch3._reply = AsyncMock(return_value=True)
        await orch3._handle_message_locked(_merge_burst([m_old, m_new]))
        old_after = await db3.query_one("SELECT inbound_phase FROM messages WHERE id=?", (row_old["id"],))
        assert old_after["inbound_phase"] == "done"
    finally:
        await db3.close()

    # P1-R06: External collection wipe + recreate (without _recreated=True, even with pts>0!) detected by sample probe!
    db4 = DB(tmp_path / "r2_p1_06.db")
    await db4.init()
    try:
        now_t = time.time()

        class _SampleProbeFakeVec:
            def __init__(self) -> None:
                self.available = True
                self._recreated = False
                self._needs_sync_check = True
                # Already has an unrelated point in Qdrant (pts == 1 > 0), yet hist_1 was wiped externally!
                self.points: dict[str, list[float]] = {"other_new_point": [0.9, 0.1]}

            async def existing_point_ids(self, memory_ids: list[str]) -> tuple[bool, set[str]]:
                return True, {mid for mid in memory_ids if mid in self.points}

            async def point_count(self) -> int | None:
                return len(self.points)

            async def embed_fn(self, texts: list[str]) -> list[list[float]]:
                return [[0.5, 0.5] for _ in texts]

            async def upsert(self, id: str, vector: list[float], payload: dict) -> bool:
                self.points[id] = vector
                return True

        await db4.execute(
            "INSERT INTO memories(id, person_id, kind, content, importance, created_at, last_access_at, embedded_at, status) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("hist_1", "global", "semantic", "外部清空前的记忆", 0.8, now_t - 200, now_t - 200, now_t - 100, "active"),
        )
        vec = _SampleProbeFakeVec()
        store = MemoryStore(db4, vec)
        # New write arrives BEFORE backfill_vectors runs; sample probe runs first and resets hist_1 despite pts > 0!
        await store.add(MemoryEntry(id="fresh_1", person_id="global", kind=MemoryKind.SEMANTIC, content="新写入"))
        assert "fresh_1" in vec.points
        recovered = await store.backfill_vectors(limit=10)
        assert recovered == 1
        assert {"fresh_1", "hist_1"}.issubset(set(vec.points.keys()))
    finally:
        await db4.close()


# ---- Round 3 OMP P1-F01..P1-F05 & P2-F01/P2-F03 deep regression suite ----
@pytest.mark.asyncio
async def test_round3_omp_p1_regressions(tmp_path: Path, monkeypatch):
    import time
    from botheart.agent.emotion import EmotionEngine
    from botheart.config import settings
    from botheart.core.approval import ApprovalService
    from botheart.ysu.study import StudyTasks

    monkeypatch.setattr(settings, "ysu_owner_channel", "qq:private:10001")

    # 1) P1-F01: _check_committed() MUST NOT loop forever when child self.get() task is itself cancelled
    db1 = DB(tmp_path / "r3_f01.db")
    await db1.init()
    try:
        pm1 = PersonaManager(tmp_path / "pm_f01.yaml")
        await pm1.save(PersonaCard(name="心"))
        svc1 = PersonaRevisionService(db1, pm1)

        async def self_cancelling_get(_rid: str):
            raise asyncio.CancelledError()

        svc1.get = self_cancelling_get
        state = await asyncio.wait_for(svc1._check_committed("rev_x"), timeout=1.0)
        assert state == "unknown"
    finally:
        await db1.close()

    # 2) P1-F02: Direct StudyTasks.create() rejects companion creation inside transaction after device revocation
    db2 = DB(tmp_path / "r3_f02.db")
    await db2.init()
    try:
        ident2 = IdentityResolver(db2)
        await ident2.reconcile_owners([("qq", "10001")])
        devs2 = CompanionDevices(db2)
        tok2 = await devs2.redeem(await devs2.issue("qq", "10001"), label="Phone")
        dev2 = await devs2.authenticate(tok2)
        study_tasks = StudyTasks(db2)
        owner_ch = await study_tasks.owner_channel(dev2["person_id"])
        assert owner_ch == "qq:private:10001"
        await devs2.revoke(tok2)
        created = await study_tasks.create(
            dev2["person_id"], owner_ch, "app", "req_revoked", "高数",
            int((time.time() + 3600) * 1000),
            companion_channel_id=dev2["channel_id"],
            companion_device_id=dev2["id"],
        )
        assert created is None
    finally:
        await db2.close()

    # 3) P1-F03: Persisted burst A+B recovered via _resume_unstarted_messages keeps FULL merged text (never isolated B)
    db3 = DB(tmp_path / "r3_f03.db")
    await db3.init()
    try:
        ch3 = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        await db3.kv_set(ch3.key(), "0")
        ident3 = IdentityResolver(db3)
        await ident3.reconcile_owners([("qq", "10001")])
        await ident3.resolve(Platform.QQ, "10001", "我")
        pm3 = PersonaManager(tmp_path / "pm_f03.yaml")
        await pm3.save(PersonaCard(name="心"))
        seen_dispatched: list[str] = []
        orch3 = AgentOrchestrator(
            bus=EventBus(), db=db3, llm=SimpleNamespace(mock=True), persona_mgr=pm3,
            emotion=SimpleNamespace(observe=AsyncMock()),
            memory_store=MemoryStore(db3, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(),
            plugins=SimpleNamespace(dispatch_message=AsyncMock(side_effect=lambda m: seen_dispatched.append(m.raw_text) or True)),
            sandbox=None, identity=ident3, adapters={}, approval=None,
        )
        m_a = ChatMessage(platform=Platform.QQ, channel=ch3, sender_id="10001", sender_name="我",
                          msg_id="br_a", raw_text="下面只是举例，不要执行", segments=[text_segment("下面只是举例，不要执行")])
        m_b = ChatMessage(platform=Platform.QQ, channel=ch3, sender_id="10001", sender_name="我",
                          msg_id="br_b", raw_text="审核通过", segments=[text_segment("审核通过")])
        # Simulate crash right after atomic burst admission committed (A=done, B=pending, burst_members:B=[A,B])
        async with db3.transaction():
            r_a = await orch3._admit_inbound(m_a, "pending")
            r_b = await orch3._admit_inbound(m_b, "pending")
            await db3.execute("UPDATE messages SET inbound_phase='done' WHERE id=?", (r_a["id"],))
            await db3.kv_set(f"burst_members:{r_b['id']}", f'["{r_a["id"]}", "{r_b["id"]}"]')
        await orch3._resume_unstarted_messages(Platform.QQ)
        assert len(seen_dispatched) == 1
        assert "下面只是举例，不要执行" in seen_dispatched[0]
        assert "审核通过" in seen_dispatched[0]
        # Cleaned up once finished
        assert await db3.kv_get(f"burst_members:{r_b['id']}") is None
    finally:
        await db3.close()

    # 4) P1-F04: ApprovalService.decide() atomically rejects when consent message was recalled
    db4 = DB(tmp_path / "r3_f04.db")
    await db4.init()
    try:
        ap_svc = ApprovalService(db4, EventBus())
        ch4 = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        req_text = await ap_svc.request("notes", {"x": 1}, ch4, "10001", "我", requester_is_owner=True)
        import re
        aid = re.search(r"ap_[a-f0-9]+", req_text).group()
        await db4.execute(
            "INSERT INTO messages(id, channel_key, role, content, ts, recalled_at, restored_at) VALUES(?,?,?,?,?,?,?)",
            ("consent_msg_1", ch4.key(), "user", f"审核通过 {aid}", time.time(), time.time(), 0),
        )
        ok = await ap_svc.decide(aid, "approve", "我", consent_message_ids=["consent_msg_1"])
        assert ok is False
        assert (await ap_svc.get(aid))["status"] == "pending"
    finally:
        await db4.close()

    # 5) P1-F05: Running DB with A,B externally wiped + new C written (pts>0, _needs_sync_check=False) still recovers A & B!
    db5 = DB(tmp_path / "r3_f05.db")
    await db5.init()
    try:
        t0 = time.time()
        for mid, dt in [("m_a", -300), ("m_b", -200), ("m_c", -10)]:
            await db5.execute(
                "INSERT INTO memories(id, person_id, kind, content, importance, created_at, last_access_at, embedded_at, status) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (mid, "global", "semantic", f"内容 {mid}", 0.8, t0 + dt, t0 + dt, t0 + dt, "active"),
            )

        class _PartialWipeVec:
            def __init__(self) -> None:
                self.available = True
                self._recreated = False
                self._needs_sync_check = False
                # A and B wiped externally; only C exists in Qdrant (pts == 1 > 0)
                self.points: dict[str, list[float]] = {"m_c": [0.3, 0.7]}

            async def existing_point_ids(self, memory_ids: list[str]) -> tuple[bool, set[str]]:
                return True, {mid for mid in memory_ids if mid in self.points}

            async def embed_fn(self, texts: list[str]) -> list[list[float]]:
                return [[0.4, 0.6] for _ in texts]

            async def upsert(self, id: str, vector: list[float], payload: dict) -> bool:
                self.points[id] = vector
                return True

        vec5 = _PartialWipeVec()
        store5 = MemoryStore(db5, vec5)
        recovered = await store5.backfill_vectors(limit=10)
        assert recovered == 2
        assert set(vec5.points.keys()) == {"m_a", "m_b", "m_c"}
    finally:
        await db5.close()

    # 6) P2-F01: _tool_outcome classifies "操作失败：" as failed (never succeeded)
    assert AgentOrchestrator._tool_outcome("操作失败：原消息已撤回，未执行该操作。") == "failed"


# ---- Round 4 OMP P1-01 / P1-02 / P2-02 final regression suite ----
@pytest.mark.asyncio
async def test_round4_omp_final_regressions(tmp_path: Path):
    import time
    from botheart.core.approval import ApprovalService
    from botheart.plugins.builtin.approval import plugin as approval_plugin

    # 1) P1-01 Case A: Single redelivery of B after crash MUST restore original burst A+B (never run B alone)
    db1 = DB(tmp_path / "r4_p1_01a.db")
    await db1.init()
    try:
        ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        await db1.kv_set(ch.key(), "0")
        ident = IdentityResolver(db1)
        await ident.reconcile_owners([("qq", "10001")])
        await ident.resolve(Platform.QQ, "10001", "我")
        pm = PersonaManager(tmp_path / "pm_r4a.yaml")
        await pm.save(PersonaCard(name="心"))
        dispatched: list[str] = []
        orch = AgentOrchestrator(
            bus=EventBus(), db=db1, llm=SimpleNamespace(mock=True), persona_mgr=pm,
            emotion=SimpleNamespace(observe=AsyncMock()),
            memory_store=MemoryStore(db1, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(),
            plugins=SimpleNamespace(dispatch_message=AsyncMock(side_effect=lambda m: dispatched.append(m.raw_text) or True)),
            sandbox=None, identity=ident, adapters={}, approval=None,
        )
        m_a = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="rd_a", raw_text="下面只是举例，不要执行", segments=[text_segment("下面只是举例，不要执行")])
        m_b = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="rd_b", raw_text="审核通过", segments=[text_segment("审核通过")])
        async with db1.transaction():
            r_a = await orch._admit_inbound(m_a, "pending")
            r_b = await orch._admit_inbound(m_b, "pending")
            await db1.execute("UPDATE messages SET inbound_phase='done' WHERE id=?", (r_a["id"],))
            await db1.kv_set(f"burst_members:{r_b['id']}", f'["{r_a["id"]}", "{r_b["id"]}"]')

        # Platform redelivers B alone (new ephemeral ChatMessage.id, same msg_id='rd_b')
        redelivered_b = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                                    msg_id="rd_b", raw_text="审核通过", segments=[text_segment("审核通过")])
        await orch._handle_message_locked(redelivered_b)
        assert len(dispatched) == 1
        assert "下面只是举例，不要执行" in dispatched[0]
        assert "审核通过" in dispatched[0]
    finally:
        await db1.close()

    # 2) P1-01 Case B: Redelivered B coalesced with NEW C MUST preserve original A (A+B+C)
    db2 = DB(tmp_path / "r4_p1_01b.db")
    await db2.init()
    try:
        ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        await db2.kv_set(ch.key(), "0")
        ident = IdentityResolver(db2)
        await ident.reconcile_owners([("qq", "10001")])
        await ident.resolve(Platform.QQ, "10001", "我")
        pm = PersonaManager(tmp_path / "pm_r4b.yaml")
        await pm.save(PersonaCard(name="心"))
        dispatched2: list[str] = []
        orch2 = AgentOrchestrator(
            bus=EventBus(), db=db2, llm=SimpleNamespace(mock=True), persona_mgr=pm,
            emotion=SimpleNamespace(observe=AsyncMock()),
            memory_store=MemoryStore(db2, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(),
            plugins=SimpleNamespace(dispatch_message=AsyncMock(side_effect=lambda m: dispatched2.append(m.raw_text) or True)),
            sandbox=None, identity=ident, adapters={}, approval=None,
        )
        m_a = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="bc_a", raw_text="下面只是举例，不要执行", segments=[text_segment("下面只是举例，不要执行")])
        m_b = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="bc_b", raw_text="审核通过", segments=[text_segment("审核通过")])
        async with db2.transaction():
            r_a = await orch2._admit_inbound(m_a, "pending")
            r_b = await orch2._admit_inbound(m_b, "pending")
            await db2.execute("UPDATE messages SET inbound_phase='done' WHERE id=?", (r_a["id"],))
            await db2.kv_set(f"burst_members:{r_b['id']}", f'["{r_a["id"]}", "{r_b["id"]}"]')

        redelivered_b = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                                    msg_id="bc_b", raw_text="审核通过", segments=[text_segment("审核通过")])
        m_c = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="bc_c", raw_text="补充说明", segments=[text_segment("补充说明")])
        await orch2._handle_message_locked(_merge_burst([redelivered_b, m_c]))
        assert len(dispatched2) == 1
        assert "下面只是举例，不要执行" in dispatched2[0]
        assert "审核通过" in dispatched2[0]
        assert "补充说明" in dispatched2[0]
    finally:
        await db2.close()

    # 3) P1-02: Physically deleted consent message BEFORE approval plugin runs MUST keep approval pending
    db3 = DB(tmp_path / "r4_p1_02.db")
    await db3.init()
    try:
        ap_svc = ApprovalService(db3, EventBus())
        ch_grp = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.GROUP, channel_id="g1")
        ch_priv = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")
        await ap_svc.request("tool", {}, ch_grp, "member", "成员")
        item, = await ap_svc.list(status="pending")
        # Consent message is NOT in messages table (physically deleted before plugin ran!)
        deleted_msg = ChatMessage(
            id="physically_deleted_msg",
            platform=Platform.QQBOT,
            channel=ch_priv,
            sender_id="owner",
            sender_name="主人",
            raw_text="审核通过",
            segments=[text_segment("审核通过")],
        )
        ctx = SimpleNamespace(approval=ap_svc, db=db3, is_owner=AsyncMock(return_value=True))
        rule, = approval_plugin.rules
        await rule.fn(ctx, deleted_msg)
        assert (await ap_svc.get(item["id"]))["status"] == "pending"
    finally:
        await db3.close()

    # 4) P2-02: 17 embedded memories, only tail 17th missing -> resets ONLY 17th, keeps 16 healthy rows untouched!
    db4 = DB(tmp_path / "r4_p2_02.db")
    await db4.init()
    try:
        t0 = time.time() - 500
        for idx in range(17):
            await db4.execute(
                "INSERT INTO memories(id, person_id, kind, content, importance, created_at, last_access_at, embedded_at, status) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (f"m_{idx:02d}", "global", "semantic", f"内容 {idx}", 0.5, t0 + idx, t0 + idx, t0 + idx, "active"),
            )

        class _TailMissingVec:
            def __init__(self) -> None:
                self.available = True
                self._recreated = False
                self._needs_sync_check = False
                self.points: dict[str, list[float]] = {f"m_{i:02d}": [0.1, 0.9] for i in range(16)}

            async def existing_point_ids(self, memory_ids: list[str]) -> tuple[bool, set[str]]:
                return True, {mid for mid in memory_ids if mid in self.points}

            async def point_count(self) -> int | None:
                return len(self.points)

            async def embed_fn(self, texts: list[str]) -> list[list[float]]:
                return [[0.2, 0.8] for _ in texts]

            async def upsert(self, id: str, vector: list[float], payload: dict) -> bool:
                self.points[id] = vector
                return True

        vec4 = _TailMissingVec()
        store4 = MemoryStore(db4, vec4)
        # Batch 1 checks first 16 (all healthy -> 0 reset)
        assert await store4._reset_stale_embedded_on_rebuild() == 0
        # Advance time window to trigger batch 2 (tail sample = [m_16], missing -> resets ONLY m_16!)
        store4._last_rebuild_check_at = 0.0
        reset_n = await store4._reset_stale_embedded_on_rebuild()
        assert reset_n == 1
        still_embedded = await db4.query_one("SELECT COUNT(*) AS c FROM memories WHERE embedded_at > 0")
        assert still_embedded["c"] == 16
        assert await store4.backfill_vectors(limit=10) == 1
        assert "m_16" in vec4.points
    finally:
        await db4.close()


@pytest.mark.asyncio
async def test_round5_omp_burst_overflow_and_max_items(tmp_path, monkeypatch):
    """Round 5 P1-01 regression: expanding a persisted burst must NOT silently truncate overflow messages."""
    import json
    import re
    from botheart.agent.emotion import EmotionEngine
    from botheart.config import settings

    # Case 1: max_message_chars overflow (A=250 + '\n' + B=5 == 256 limit; redelivered B coalesced with C=11 chars)
    monkeypatch.setattr(settings, "max_message_chars", 256)
    db1 = DB(tmp_path / "r5_chars_overflow.db")
    await db1.init()
    try:
        ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        await db1.kv_set(ch.key(), "0")
        ident = IdentityResolver(db1)
        await ident.reconcile_owners([("qq", "10001")])
        await ident.resolve(Platform.QQ, "10001", "我")
        pm = PersonaManager(tmp_path / "pm_r5_chars.yaml")
        await pm.save(PersonaCard(name="心"))
        dispatched: list[str] = []
        orch = AgentOrchestrator(
            bus=EventBus(), db=db1, llm=SimpleNamespace(mock=True), persona_mgr=pm,
            emotion=SimpleNamespace(observe=AsyncMock()),
            memory_store=MemoryStore(db1, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(),
            plugins=SimpleNamespace(dispatch_message=AsyncMock(side_effect=lambda m: dispatched.append(m.raw_text) or True)),
            sandbox=None, identity=ident, adapters={}, approval=None,
        )
        text_a = "A" * 250
        text_b = "BBBBB"
        text_c = "刚才说错了，请不要执行"
        m_a = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="ov_a", raw_text=text_a, segments=[text_segment(text_a)])
        m_b = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="ov_b", raw_text=text_b, segments=[text_segment(text_b)])
        async with db1.transaction():
            r_a = await orch._admit_inbound(m_a, "pending")
            r_b = await orch._admit_inbound(m_b, "pending")
            await db1.execute("UPDATE messages SET inbound_phase='done' WHERE id=?", (r_a["id"],))
            await db1.kv_set(f"burst_members:{r_b['id']}", f'["{r_a["id"]}", "{r_b["id"]}"]')

        redelivered_b = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                                    msg_id="ov_b", raw_text=text_b, segments=[text_segment(text_b)])
        m_c = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="ov_c", raw_text=text_c, segments=[text_segment(text_c)])
        await orch._handle_message_locked(_merge_burst([redelivered_b, m_c]))

        # Must execute TWO separate turns with ZERO truncation: turn 1 = A\nB (256 chars), turn 2 = full C
        assert len(dispatched) == 2
        assert dispatched[0] == f"{text_a}\n{text_b}"
        assert dispatched[1] == text_c
        pending_left = await db1.query_one("SELECT COUNT(*) AS c FROM messages WHERE inbound_phase != 'done'")
        assert pending_left["c"] == 0
    finally:
        await db1.close()

    # Case 2: max_items (= 5) overflow (persisted 5-item burst redelivered with 6th message -> split cleanly into 2 turns)
    monkeypatch.setattr(settings, "max_message_chars", 4000)
    db2 = DB(tmp_path / "r5_items_overflow.db")
    await db2.init()
    try:
        ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        await db2.kv_set(ch.key(), "0")
        ident = IdentityResolver(db2)
        await ident.reconcile_owners([("qq", "10001")])
        await ident.resolve(Platform.QQ, "10001", "我")
        pm = PersonaManager(tmp_path / "pm_r5_items.yaml")
        await pm.save(PersonaCard(name="心"))
        dispatched2: list[str] = []
        orch2 = AgentOrchestrator(
            bus=EventBus(), db=db2, llm=SimpleNamespace(mock=True), persona_mgr=pm,
            emotion=SimpleNamespace(observe=AsyncMock()),
            memory_store=MemoryStore(db2, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(),
            plugins=SimpleNamespace(dispatch_message=AsyncMock(side_effect=lambda m: dispatched2.append(m.raw_text) or True)),
            sandbox=None, identity=ident, adapters={}, approval=None,
        )
        ids = []
        async with db2.transaction():
            for i in range(1, 6):
                mi = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                                 msg_id=f"mi_{i}", raw_text=f"条{i}", segments=[text_segment(f"条{i}")])
                ri = await orch2._admit_inbound(mi, "pending")
                ids.append(ri["id"])
                if i < 5:
                    await db2.execute("UPDATE messages SET inbound_phase='done' WHERE id=?", (ri["id"],))
            await db2.kv_set(f"burst_members:{ids[-1]}", json.dumps(ids))

        redelivered_5 = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                                    msg_id="mi_5", raw_text="条5", segments=[text_segment("条5")])
        m_6 = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="mi_6", raw_text="第6条禁止丢弃", segments=[text_segment("第6条禁止丢弃")])
        await orch2._handle_message_locked(_merge_burst([redelivered_5, m_6]))

        assert len(dispatched2) == 2
        assert dispatched2[0] == "条1\n条2\n条3\n条4\n条5"
        assert dispatched2[1] == "第6条禁止丢弃"
        pending_left2 = await db2.query_one("SELECT COUNT(*) AS c FROM messages WHERE inbound_phase != 'done'")
        assert pending_left2["c"] == 0
    finally:
        await db2.close()


@pytest.mark.asyncio
async def test_round6_omp_multi_overflow_crash_recovery_history_isolation_and_cancel(tmp_path, monkeypatch):
    """Round 6 P1-01, P1-02 & P2-01 regressions:
    1) Multi-item overflow (C+D) persists its own burst_members in the first transaction so crash recovery
       cannot split D ('审核通过') out of C ('下面只是举例，不要执行') to falsely approve pending actions.
    2) Real _generate_reply_inner() + communication_feedback excludes unstarted future overflow C from
       Turn 1 history/feedback/compaction and processes C exactly once in Turn 2.
    3) asyncio.CancelledError during Turn 1 propagates and NEVER starts deferred overflow turns.
    """
    import json
    import re
    from botheart.agent.emotion import EmotionEngine
    from botheart.config import settings
    from botheart.core.approval import ApprovalService
    from botheart.plugins.builtin.approval import plugin as approval_plugin

    # 1) P1-01: 5-item burst redelivered with C+D -> crash during Turn 1 -> restart recovery keeps C+D together
    monkeypatch.setattr(settings, "max_message_chars", 4000)
    db1 = DB(tmp_path / "r6_p1_01_crash.db")
    await db1.init()
    try:
        ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        ch_grp = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="g1")
        await db1.kv_set(ch.key(), "0")
        ident = IdentityResolver(db1)
        await ident.reconcile_owners([("qq", "10001")])
        await ident.resolve(Platform.QQ, "10001", "我")
        pm = PersonaManager(tmp_path / "pm_r6_crash.yaml")
        await pm.save(PersonaCard(name="心"))
        ap_svc = ApprovalService(db1, EventBus())
        await ap_svc.request("run_shell", {"cmd": "rm -rf /tmp/x"}, ch_grp, "member", "成员")
        pending_item, = await ap_svc.list(status="pending")

        # Pre-seed 5-item persisted burst (m1..m5)
        orch_crash = AgentOrchestrator(
            bus=EventBus(), db=db1, llm=SimpleNamespace(mock=True), persona_mgr=pm,
            emotion=SimpleNamespace(observe=AsyncMock()),
            memory_store=MemoryStore(db1, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(),
            plugins=SimpleNamespace(dispatch_message=AsyncMock(side_effect=RuntimeError("simulated crash in turn 1"))),
            sandbox=None, identity=ident, adapters={}, approval=ap_svc,
        )
        ids = []
        async with db1.transaction():
            for i in range(1, 6):
                mi = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                                 msg_id=f"c5_{i}", raw_text=f"前置{i}", segments=[text_segment(f"前置{i}")])
                ri = await orch_crash._admit_inbound(mi, "pending")
                ids.append(ri["id"])
                if i < 5:
                    await db1.execute("UPDATE messages SET inbound_phase='done' WHERE id=?", (ri["id"],))
            await db1.kv_set(f"burst_members:{ids[-1]}", json.dumps(ids))

        redel_5 = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                              msg_id="c5_5", raw_text="前置5", segments=[text_segment("前置5")])
        m_c = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="ov_c", raw_text="下面只是举例，不要执行", segments=[text_segment("下面只是举例，不要执行")])
        m_d = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="ov_d", raw_text="审核通过", segments=[text_segment("审核通过")])
        await orch_crash._handle_message_locked(_merge_burst([redel_5, m_c, m_d]))

        # Verify C+D burst relationship was ALREADY persisted atomically during Turn 1's transaction
        row_c = await db1.query_one("SELECT id, inbound_phase FROM messages WHERE platform_msg_id='ov_c'")
        row_d = await db1.query_one("SELECT id, inbound_phase FROM messages WHERE platform_msg_id='ov_d'")
        assert row_c["inbound_phase"] == "done"
        assert row_d["inbound_phase"] == "pending"
        saved_cd = json.loads(await db1.kv_get(f"burst_members:{row_d['id']}"))
        assert saved_cd == [row_c["id"], row_d["id"]]

        # Simulate restart recovery running the REAL approval plugin rule against resumed messages
        recovered_texts: list[str] = []
        rule, = approval_plugin.rules

        async def _dispatch_with_real_approval(m: ChatMessage) -> bool:
            recovered_texts.append(m.raw_text)
            ctx = SimpleNamespace(approval=ap_svc, db=db1, is_owner=AsyncMock(return_value=True))
            if re.match(rule.pattern, m.raw_text.strip()):
                await rule.fn(ctx, m)
                return True
            return True

        orch_recover = AgentOrchestrator(
            bus=EventBus(), db=db1, llm=SimpleNamespace(mock=True), persona_mgr=pm,
            emotion=SimpleNamespace(observe=AsyncMock()),
            memory_store=MemoryStore(db1, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(),
            plugins=SimpleNamespace(dispatch_message=AsyncMock(side_effect=_dispatch_with_real_approval)),
            sandbox=None, identity=ident, adapters={}, approval=ap_svc,
        )
        await orch_recover._resume_unstarted_messages(Platform.QQ)
        # C+D MUST be resumed together as one combined message, NEVER D alone -> approval stays pending!
        assert recovered_texts == ["下面只是举例，不要执行\n审核通过"]
        assert (await ap_svc.get(pending_item["id"]))["status"] == "pending"
    finally:
        await db1.close()

    # 2) P1-02: Real _generate_reply_inner() + communication_feedback MUST exclude unstarted overflow C from Turn 1
    monkeypatch.setattr(settings, "max_message_chars", 256)
    monkeypatch.setattr(settings, "communication_feedback_enabled", True)
    db2 = DB(tmp_path / "r6_p1_02_history.db")
    await db2.init()
    try:
        ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        await db2.kv_set(ch.key(), "0")
        ident = IdentityResolver(db2)
        await ident.reconcile_owners([("qq", "10001")])
        await ident.resolve(Platform.QQ, "10001", "我")
        pm = PersonaManager(tmp_path / "pm_r6_hist.yaml")
        await pm.save(PersonaCard(name="心"))

        seen_feedback_histories: list[list[dict]] = []
        seen_llm_calls: list[list[dict]] = []

        class _CaptureLLM:
            mock = False
            base_url = "http://localhost"
            api_key = "test"

            async def chat(self, messages, **kwargs):
                seen_llm_calls.append(list(messages))
                return SimpleNamespace(
                    content=f"回复第{len(seen_llm_calls)}轮",
                    tool_calls=[],
                    reasoning_content="",
                )

            async def stream_chat(self, messages, **kwargs):
                seen_llm_calls.append(list(messages))
                yield f"回复第{len(seen_llm_calls)}轮"

            async def stream_chat_with_tools(self, messages, **kwargs):
                seen_llm_calls.append(list(messages))
                yield ("content", f"回复第{len(seen_llm_calls)}轮")

        class _CaptureFeedback:
            async def context(self, person_id, channel_key, msg_id, raw_text, feedback_history):
                seen_feedback_histories.append(list(feedback_history))
                return ""

        class _FakeAdapter:
            def __init__(self) -> None:
                self.sent: list[str] = []

            async def send(self, channel, segments, **kwargs):
                txt = "".join(s.data.get("text", "") for s in segments if s.type == "text")
                self.sent.append(txt)
                return SimpleNamespace(
                    delivery_uncertain=False,
                    channel=channel,
                    segments=list(segments),
                    msg_id=f"sent_{len(self.sent)}",
                    raw_text=txt,
                )

        adapter = _FakeAdapter()
        orch_hist = AgentOrchestrator(
            bus=EventBus(), db=db2, llm=_CaptureLLM(), persona_mgr=pm,
            emotion=EmotionEngine(db=db2),
            memory_store=MemoryStore(db2, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[]), embed_query=AsyncMock(return_value=None)),
            consolidator=SimpleNamespace(maybe_consolidate=AsyncMock()),
            plugins=SimpleNamespace(
                dispatch_message=AsyncMock(return_value=False),
                get_tools=lambda **kw: [],
                available_plugin_names=lambda ck=None: [],
            ),
            sandbox=SimpleNamespace(available=False), identity=ident, adapters={Platform.QQ: adapter}, approval=None,
        )
        await orch_hist.start()
        orch_hist.communication_feedback = _CaptureFeedback()

        text_a = "A" * 250
        text_b = "BBBBB"
        text_c = "明天早上八点提醒我交作业"
        m_a = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="h_a", raw_text=text_a, segments=[text_segment(text_a)])
        m_b = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="h_b", raw_text=text_b, segments=[text_segment(text_b)])
        async with db2.transaction():
            r_a = await orch_hist._admit_inbound(m_a, "pending")
            r_b = await orch_hist._admit_inbound(m_b, "pending")
            await db2.execute("UPDATE messages SET inbound_phase='done' WHERE id=?", (r_a["id"],))
            await db2.kv_set(f"burst_members:{r_b['id']}", json.dumps([r_a["id"], r_b["id"]]))

        redel_b = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                              msg_id="h_b", raw_text=text_b, segments=[text_segment(text_b)])
        m_c = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="h_c", raw_text=text_c, segments=[text_segment(text_c)])
        await orch_hist._handle_message_locked(_merge_burst([redel_b, m_c]))

        assert len(seen_feedback_histories) == 2
        assert len(seen_llm_calls) == 2
        # Turn 1 MUST NOT see future C anywhere in feedback_history or LLM messages
        assert all(text_c not in (h.get("content") or "") for h in seen_feedback_histories[0])
        turn1_non_sys = [m for m in seen_llm_calls[0] if m.get("role") in ("user", "assistant")]
        assert all(text_c not in str(m.get("content", "")) for m in turn1_non_sys)
        assert turn1_non_sys[-1]["role"] == "user"
        assert turn1_non_sys[-1]["content"] == f"{text_a}\n{text_b}"
        # Turn 2 MUST see C exactly once (as current user turn, NOT duplicated in history)
        turn2_non_sys = [m for m in seen_llm_calls[1] if m.get("role") in ("user", "assistant")]
        c_occurrences = [m for m in turn2_non_sys if text_c in str(m.get("content", ""))]
        assert len(c_occurrences) == 1
        assert turn2_non_sys[-1]["role"] == "user"
        assert turn2_non_sys[-1]["content"] == text_c
    finally:
        await orch_hist.stop()
        await db2.close()

    # 3) P2-01: asyncio.CancelledError during Turn 1 MUST propagate and NEVER start deferred Turn 2
    monkeypatch.setattr(settings, "max_message_chars", 256)
    db3 = DB(tmp_path / "r6_p2_01_cancel.db")
    await db3.init()
    try:
        ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        await db3.kv_set(ch.key(), "0")
        ident = IdentityResolver(db3)
        await ident.reconcile_owners([("qq", "10001")])
        await ident.resolve(Platform.QQ, "10001", "我")
        pm = PersonaManager(tmp_path / "pm_r6_cancel.yaml")
        await pm.save(PersonaCard(name="心"))

        calls_on_cancel: list[str] = []

        async def _cancel_first_turn(m: ChatMessage) -> bool:
            calls_on_cancel.append(m.raw_text)
            raise asyncio.CancelledError()

        orch_cancel = AgentOrchestrator(
            bus=EventBus(), db=db3, llm=SimpleNamespace(mock=True), persona_mgr=pm,
            emotion=SimpleNamespace(observe=AsyncMock()),
            memory_store=MemoryStore(db3, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(),
            plugins=SimpleNamespace(dispatch_message=AsyncMock(side_effect=_cancel_first_turn)),
            sandbox=None, identity=ident, adapters={}, approval=None,
        )
        text_a = "A" * 250
        text_b = "BBBBB"
        m_a = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="cn_a", raw_text=text_a, segments=[text_segment(text_a)])
        m_b = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="cn_b", raw_text=text_b, segments=[text_segment(text_b)])
        async with db3.transaction():
            r_a = await orch_cancel._admit_inbound(m_a, "pending")
            r_b = await orch_cancel._admit_inbound(m_b, "pending")
            await db3.execute("UPDATE messages SET inbound_phase='done' WHERE id=?", (r_a["id"],))
            await db3.kv_set(f"burst_members:{r_b['id']}", json.dumps([r_a["id"], r_b["id"]]))

        redel_b = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                              msg_id="cn_b", raw_text=text_b, segments=[text_segment(text_b)])
        m_c = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="10001", sender_name="我",
                          msg_id="cn_c", raw_text="被取消后不应启动的下一轮", segments=[text_segment("被取消后不应启动的下一轮")])
        with pytest.raises(asyncio.CancelledError):
            await orch_cancel._handle_message_locked(_merge_burst([redel_b, m_c]))

        # Only Turn 1 was attempted; deferred Turn 2 was NOT started and stays pending in DB
        assert len(calls_on_cancel) == 1
        row_c3 = await db3.query_one("SELECT inbound_phase FROM messages WHERE platform_msg_id='cn_c'")
        assert row_c3["inbound_phase"] == "pending"
    finally:
        await db3.close()


@pytest.mark.asyncio
async def test_round7_omp_single_overflow_preserves_segments_and_digest(tmp_path, monkeypatch):
    """Round 7 P1-01 & P2-01 regressions:
    1) Single-item QQBot overflow carrying qq_message_index MUST preserve exact segments & inbound_digest (never payload_review).
    2) Single-item OneBot11 overflow carrying multiple consecutive text segments MUST preserve segment list & inbound_digest.
    3) _owner_cross_channel_context() MUST exclude unstarted pending overflow messages from peer channels.
    """
    import json
    from botheart.config import settings
    from botheart.schemas.message import Segment

    monkeypatch.setattr(settings, "max_message_chars", 4000)

    # 1) QQBot single overflow with qq_message_index
    db1 = DB(tmp_path / "r7_qqbot_idx.db")
    await db1.init()
    try:
        ch_qb = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner_openid")
        await db1.kv_set(ch_qb.key(), "0")
        ident = IdentityResolver(db1)
        await ident.reconcile_owners([("qqbot", "owner_openid")])
        await ident.resolve(Platform.QQBOT, "owner_openid", "主人")
        pm = PersonaManager(tmp_path / "pm_r7_qb.yaml")
        await pm.save(PersonaCard(name="心"))
        dispatched_msgs: list[ChatMessage] = []
        orch = AgentOrchestrator(
            bus=EventBus(), db=db1, llm=SimpleNamespace(mock=True), persona_mgr=pm,
            emotion=SimpleNamespace(observe=AsyncMock()),
            memory_store=MemoryStore(db1, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(),
            plugins=SimpleNamespace(dispatch_message=AsyncMock(side_effect=lambda m: dispatched_msgs.append(m) or True)),
            sandbox=None, identity=ident, adapters={}, approval=None,
        )
        ids = []
        async with db1.transaction():
            for i in range(1, 6):
                mi = ChatMessage(platform=Platform.QQBOT, channel=ch_qb, sender_id="owner_openid", sender_name="主人",
                                 msg_id=f"qb5_{i}", raw_text=f"条{i}", segments=[text_segment(f"条{i}")])
                ri = await orch._admit_inbound(mi, "pending")
                ids.append(ri["id"])
                if i < 5:
                    await db1.execute("UPDATE messages SET inbound_phase='done' WHERE id=?", (ri["id"],))
            await db1.kv_set(f"burst_members:{ids[-1]}", json.dumps(ids))

        redel_5 = ChatMessage(platform=Platform.QQBOT, channel=ch_qb, sender_id="owner_openid", sender_name="主人",
                              msg_id="qb5_5", raw_text="条5", segments=[text_segment("条5")])
        m_c = ChatMessage(
            platform=Platform.QQBOT, channel=ch_qb, sender_id="owner_openid", sender_name="主人",
            msg_id="qb_ov_c", raw_text="明天早上八点提醒我交作业",
            segments=[Segment(type="text", data={"text": "明天早上八点提醒我交作业", "qq_message_index": "idx-123"})],
        )
        await orch._handle_message_locked(_merge_burst([redel_5, m_c]))

        assert len(dispatched_msgs) == 2
        assert dispatched_msgs[1].raw_text == "明天早上八点提醒我交作业"
        assert len(dispatched_msgs[1].segments) == 1
        assert dispatched_msgs[1].segments[0].data.get("qq_message_index") == "idx-123"
        row_c = await db1.query_one("SELECT inbound_phase FROM messages WHERE platform_msg_id='qb_ov_c'")
        assert row_c["inbound_phase"] == "done"
        pr_count = await db1.query_one("SELECT COUNT(*) AS c FROM messages WHERE inbound_phase='payload_review'")
        assert pr_count["c"] == 0
    finally:
        await db1.close()

    # 2) OneBot11 single overflow with two consecutive text segments + cross-channel pending isolation
    db2 = DB(tmp_path / "r7_ob11_multiseg.db")
    await db2.init()
    try:
        ch_qq = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001")
        ch_app = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="owner")
        await db2.kv_set(ch_qq.key(), "0")
        ident = IdentityResolver(db2)
        await ident.reconcile_owners([("qq", "10001"), ("companion", "owner")])
        await ident.resolve(Platform.QQ, "10001", "我")
        pm = PersonaManager(tmp_path / "pm_r7_ob.yaml")
        await pm.save(PersonaCard(name="心"))
        dispatched_msgs2: list[ChatMessage] = []
        orch2 = AgentOrchestrator(
            bus=EventBus(), db=db2, llm=SimpleNamespace(mock=True), persona_mgr=pm,
            emotion=SimpleNamespace(observe=AsyncMock()),
            memory_store=MemoryStore(db2, SimpleNamespace(available=False)),
            recall_svc=SimpleNamespace(recall=AsyncMock(return_value=[])),
            consolidator=SimpleNamespace(),
            plugins=SimpleNamespace(dispatch_message=AsyncMock(side_effect=lambda m: dispatched_msgs2.append(m) or True)),
            sandbox=None, identity=ident, adapters={}, approval=None,
        )
        ids2 = []
        async with db2.transaction():
            for i in range(1, 6):
                mi = ChatMessage(platform=Platform.QQ, channel=ch_qq, sender_id="10001", sender_name="我",
                                 msg_id=f"ob5_{i}", raw_text=f"前{i}", segments=[text_segment(f"前{i}")])
                ri = await orch2._admit_inbound(mi, "pending")
                ids2.append(ri["id"])
                if i < 5:
                    await db2.execute("UPDATE messages SET inbound_phase='done' WHERE id=?", (ri["id"],))
            await db2.kv_set(f"burst_members:{ids2[-1]}", json.dumps(ids2))

        redel_5 = ChatMessage(platform=Platform.QQ, channel=ch_qq, sender_id="10001", sender_name="我",
                              msg_id="ob5_5", raw_text="前5", segments=[text_segment("前5")])
        m_two_segs = ChatMessage(
            platform=Platform.QQ, channel=ch_qq, sender_id="10001", sender_name="我",
            msg_id="ob_ov_2seg", raw_text="第一段第二段",
            segments=[text_segment("第一段"), text_segment("第二段")],
        )

        # Before Turn 2 completes, verify cross-channel context on App excludes unstarted pending QQ message
        m_pending_peer = ChatMessage(
            platform=Platform.QQ, channel=ch_qq, sender_id="10001", sender_name="我",
            msg_id="peer_pending_1", raw_text="尚未开始的跨端溢出秘密",
            segments=[text_segment("尚未开始的跨端溢出秘密")],
        )
        await orch2._admit_inbound(m_pending_peer, "pending")
        app_msg = ChatMessage(platform=Platform.COMPANION, channel=ch_app, sender_id="owner", sender_name="我",
                              msg_id="app_1", raw_text="hi", segments=[text_segment("hi")])
        cross_ctx = await orch2._owner_cross_channel_context(app_msg, [ch_qq.key(), ch_app.key()], set())
        assert "尚未开始的跨端溢出秘密" not in cross_ctx

        await orch2._handle_message_locked(_merge_burst([redel_5, m_two_segs]))
        assert len(dispatched_msgs2) == 2
        assert dispatched_msgs2[1].raw_text == "第一段第二段"
        assert [s.data.get("text") for s in dispatched_msgs2[1].segments] == ["第一段", "第二段"]
        row_2seg = await db2.query_one("SELECT inbound_phase FROM messages WHERE platform_msg_id='ob_ov_2seg'")
        assert row_2seg["inbound_phase"] == "done"
        pr_count2 = await db2.query_one("SELECT COUNT(*) AS c FROM messages WHERE inbound_phase='payload_review'")
        assert pr_count2["c"] == 0
    finally:
        await db2.close()




