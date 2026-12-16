"""Regression tests for Round 1 & Round 2 OMP (magpie/codex/gpt-6.3-astra) review direct fixes."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from botheart.agent.workbench import WorkBench
from botheart.core.clock import local_tz
from botheart.core.db import DB
from botheart.core.scheduler import SchedulerService
from botheart.douyin_streak import DouyinStreakService, StreakTargetConfig
from botheart.life import _read_open_tasks_summary, build_rich_brief, early_class_warning
from botheart.memory.consolidate import MemoryConsolidator
from botheart.memory.store import MemoryStore
from botheart.memory.vector import VectorStore
from botheart.plugins.base import PluginContext, PluginSendError
from botheart.plugins.builtin import agenda as agenda_plugin
from botheart.plugins.builtin import autonomous_reading as ar_plugin
from botheart.plugins.builtin import douyin_watch as dy_plugin
from botheart.plugins.builtin import github_watch as gh_plugin
from botheart.plugins.builtin import workbench as wb_plugin
from botheart.schemas.message import ChatChannel, ChatMessage, ChannelType, Platform
from botheart.tasks.store import TaskStore
from botheart.ysu.queries import parse as parse_ysu


# ---- #12: life.py early_class_warning & build_rich_brief relative day label ----
@pytest.mark.asyncio
async def test_early_class_warning_and_relative_day_label(tmp_path):
    tz = local_tz()
    day_after = datetime(2026, 12, 14, 8, 0, tzinfo=tz)
    events = [{
        "title": "操作系统",
        "starts_at": day_after.isoformat(),
        "ends_at": (day_after + timedelta(hours=2)).isoformat(),
        "location": "西教301",
    }]
    warn = early_class_warning(events, day_after.date())
    assert warn is not None
    assert warn["title"] == "操作系统"
    assert warn["time"] == "08:00"

    # Evening brief for day+2 MUST say "后天" rather than hardcoding "明天"
    db = DB(tmp_path / "life-brief.db")
    await db.init()
    try:
        chan = "qqbot:private:owner"
        await db.kv_set(
            f"agenda:personal:{chan}",
            json.dumps({
                "events": {
                    "e1": {
                        "id": "e1",
                        "title": "操作系统",
                        "starts_at": day_after.isoformat(),
                        "ends_at": (day_after + timedelta(hours=2)).isoformat(),
                        "location": "西教301",
                    }
                }
            }, ensure_ascii=False),
        )
        now_dec12 = int(datetime(2026, 12, 12, 21, 0, tzinfo=tz).timestamp())
        text = await build_rich_brief(db, chan, date(2026, 12, 14), now_dec12, mode="evening")
        assert "后天" in text
        assert "早八提醒：明天" not in text
    finally:
        await db.close()


# ---- #16: ysu/queries.py `buildings - 2` parses page 2 instead of code="2" ----
def test_ysu_buildings_page_syntax_without_campus():
    q = parse_ysu("buildings - 2")
    assert q.action == "buildings"
    assert q.code == ""
    assert q.page == 2


# ---- #18 & #21: autonomous_reading private-only & unknown reflection_id rejection ----
@pytest.mark.asyncio
async def test_autonomous_reading_blocks_group_and_unknown_reflection_id(tmp_path):
    db = DB(tmp_path / "ar.db")
    await db.init()
    try:
        group_chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.GROUP, channel_id="g1")
        group_msg = ChatMessage(platform=Platform.QQBOT, channel=group_chan, sender_id="owner", sender_name="我")
        priv_chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")
        priv_msg = ChatMessage(platform=Platform.QQBOT, channel=priv_chan, sender_id="owner", sender_name="我")

        async def is_owner(_m):
            return True

        ctx_group = SimpleNamespace(db=db, msg=group_msg, is_owner=is_owner)
        res_group = json.loads(await ar_plugin._autonomous_reading(ctx_group, action="share_card"))
        assert "error" in res_group

        ctx_priv = SimpleNamespace(db=db, msg=priv_msg, is_owner=is_owner)
        res_bad_id = json.loads(
            await ar_plugin._autonomous_reading(
                ctx_priv, action="discuss", reflection_id="nonexistent-ref-999", owner_view="很有启发"
            )
        )
        assert "error" in res_bad_id
    finally:
        await db.close()


# ---- #19 & #20: care_thread rejects ordinary threads & enforces cap beyond 30 normal threads ----
@pytest.mark.asyncio
async def test_care_thread_rejects_ordinary_thread_and_enforces_cap_past_30_threads(tmp_path):
    db = DB(tmp_path / "wb.db")
    await db.init()
    try:
        bench = WorkBench(db)
        await bench.initialize()
        await db.execute("INSERT INTO persons(id,name) VALUES('owner-p','我')")
        await db.execute(
            "INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','owner','owner-p',1)"
        )

        class FakeIdentity:
            async def resolve(self, platform, sender_id, sender_name):
                return SimpleNamespace(id="owner-p", name=sender_name)

        chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")
        msg = ChatMessage(platform=Platform.QQBOT, channel=chan, sender_id="owner", sender_name="我")

        async def is_owner(_m):
            return True

        ctx = SimpleNamespace(
            db=db,
            msg=msg,
            is_owner=is_owner,
            identity=FakeIdentity(),
            orchestrator=SimpleNamespace(workbench=bench, identity=FakeIdentity()),
        )

        # Create 3 care threads first
        care_ids = []
        for i in range(3):
            r = json.loads(await wb_plugin.care_thread(ctx, action="create", topic=f"重要事项{i}", follow_up_hours=12))
            assert r["created"] is True
            care_ids.append(r["thread"]["id"])

        # Add 32 ordinary workbench threads so care threads would be pushed past LIMIT 30
        normal_id = ""
        for i in range(32):
            t = await bench.create_thread("owner-p", chan.key(), title=f"普通任务{i}", progress="进行中")
            normal_id = t["id"]

        # #20: Creating a 4th care thread MUST still hit the cap of 3
        r4 = json.loads(await wb_plugin.care_thread(ctx, action="create", topic="第四个回访", follow_up_hours=12))
        assert "error" in r4

        # #19: care_thread.close MUST reject closing an ordinary workbench thread
        r_wrong = json.loads(await wb_plugin.care_thread(ctx, action="close", thread_id=normal_id, outcome="试图关闭"))
        assert "error" in r_wrong
        still_open = await bench.read_thread("owner-p", chan.key(), normal_id)
        assert still_open["status"] == "open"

        # #19: closing a valid care thread succeeds once, second close rejects
        r_close1 = json.loads(await wb_plugin.care_thread(ctx, action="close", thread_id=care_ids[0], outcome="结束了"))
        assert r_close1["closed"] is True
        r_close2 = json.loads(await wb_plugin.care_thread(ctx, action="close", thread_id=care_ids[0], outcome="再关一次"))
        assert "error" in r_close2
    finally:
        await db.close()


# ---- #22, #24, #25, #26: GitHub task source_channel, priority normalization, claimed dedup & brief ----
@pytest.mark.asyncio
async def test_github_task_channel_isolation_priority_and_claimed_visibility(tmp_path):
    db = DB(tmp_path / "gh-task-reg.db")
    await db.init()
    try:
        store = TaskStore(db)
        await store.init()
        chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")
        msg = ChatMessage(platform=Platform.QQBOT, channel=chan, sender_id="owner", sender_name="我")

        import contextlib

        class _FakeGuard:
            @contextlib.asynccontextmanager
            async def request(self, *_a, **_kw):
                yield

        class _FakeResp:
            status = 200

            async def json(self):
                return {
                    "title": "修复流式中断",
                    "html_url": "https://github.com/demo/app/issues/77",
                    "user": {"login": "alice"},
                    "body": "流式断连修复",
                }

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

        class _FakeSession:
            def get(self, *_a, **_kw):
                return _FakeResp()

        async def is_owner(_m):
            return True

        ctx = SimpleNamespace(db=db, msg=msg, is_owner=is_owner, guardrails=_FakeGuard())

        # #26: priority="urgent" normalizes to "high"
        res1 = await gh_plugin._create_task_from_github(
            ctx, "demo/app", 77, priority="urgent", session=_FakeSession()
        )
        assert res1["created"] is True
        task = await store.get(res1["task_id"])
        assert task is not None
        assert task["priority"] == "high"
        assert task["source_channel"] == chan.key()

        # #24: Claim task -> still included in open tasks summary & still deduplicates GitHub URL
        await store.claim(task["id"], "owner", "主人")
        open_tasks = await _read_open_tasks_summary(db, limit=10)
        assert any(t["id"] == task["id"] and t["status"] == "claimed" for t in open_tasks)

        res2 = await gh_plugin._create_task_from_github(
            ctx, "demo/app", 77, priority="high", session=_FakeSession()
        )
        assert res2.get("created", False) is False
        assert res2["deduplicated"] is True
        assert res2["task_id"] == task["id"]
    finally:
        await db.close()


# ---- #34, #35, #36: Web Panel JS contract checks ----
def test_web_panel_js_contracts():
    ext_js = Path("botheart/web/static/panel-extensions.js").read_text(encoding="utf-8")
    app_js = Path("botheart/web/static/app.js").read_text(encoding="utf-8")
    assert "item.revision" in ext_js
    assert "item.expected_revision" not in ext_js
    for field in ("rate_24h", "ok_24h", "fail_24h", "active_growth_traits", "adopted_reflections"):
        assert field in ext_js
    assert "bh:tabactivate" in app_js and "bh:tabactivate" in ext_js
    assert "bh:authchanged" in app_js and "bh:authchanged" in ext_js


# ---- R2-01 & R2-02: SchedulerService recurrence conflict & unknown-delivery crash recovery ----
@pytest.mark.asyncio
async def test_scheduler_update_advances_past_existing_delivery_and_preserves_unknown(tmp_path):
    db = DB(tmp_path / "sched.db")
    await db.init()
    try:
        delivered: list[str] = []

        class _FakeAdapter:
            async def get_profile(self):
                return SimpleNamespace(connected=True)

            async def send(self, channel, segments):
                delivered.append(channel.key())
                return SimpleNamespace(segments=[], group_msg_id="")

        adapter = _FakeAdapter()
        sched = SchedulerService(db, SimpleNamespace(get=lambda _p: adapter))
        chan = "qqbot:private:owner"
        await db.kv_set(chan, "0")

        # Create a daily reminder, record a delivery for its scheduled slot, then update clock back to same time
        job_id = await sched.add_daily(chan, "09:00", "每日吃药", "owner")
        row0 = await db.query_one("SELECT run_at FROM scheduled_tasks WHERE id=?", (job_id,))
        orig_at = float(row0["run_at"])
        await db.execute(
            "INSERT INTO reminder_deliveries(reminder_id, channel_key, scheduled_at, recorded_at, content, state) "
            "VALUES(?, ?, ?, ?, '每日吃药', 'sent')",
            (job_id, chan, orig_at, orig_at + 1),
        )
        # R2-01: update() setting clock back to 09:00 must advance past the already-recorded delivery slot
        await sched.update(job_id, chan, clock="09:00")
        row1 = await db.query_one("SELECT run_at FROM scheduled_tasks WHERE id=?", (job_id,))
        assert row1 is not None and float(row1["run_at"]) > orig_at

        # R2-02: Crash recovery with an existing 'unknown' delivery row in active recovery window must NOT delete it or re-send
        import time as _time
        run_at = _time.time() - 60.0
        job2 = await sched.add_once(chan, run_at, "一次性提醒", "owner")
        await db.execute("UPDATE scheduled_tasks SET status='claimed' WHERE id=?", (job2,))
        await db.execute(
            "INSERT INTO reminder_deliveries(reminder_id, channel_key, scheduled_at, recorded_at, content, state) "
            "VALUES(?, ?, ?, ?, '一次性提醒', 'unknown')",
            (job2, chan, run_at, run_at + 1),
        )
        await sched._recover_claimed()
        j2_row = await db.query_one("SELECT status FROM scheduled_tasks WHERE id=?", (job2,))
        d2_row = await db.query_one("SELECT state FROM reminder_deliveries WHERE reminder_id=?", (job2,))
        assert j2_row["status"] == "done"
        assert d2_row is not None and d2_row["state"] == "unknown"
        assert delivered == []
    finally:
        await db.close()


# ---- R2-03 & R3-17: agenda title ordinal & prefix boundary matching ----
def test_agenda_title_matching_guards_ordinals():
    assert agenda_plugin._title_matches_text("高数作业一", "取消高数作业一提醒") is True
    assert agenda_plugin._title_matches_text("高数作业一", "取消高数作业二提醒") is False
    assert agenda_plugin._title_matches_text("实验1", "取消实验2") is False
    assert agenda_plugin._title_matches_text("实验1", "完成日程 实验10") is False
    assert agenda_plugin._title_matches_text("实验10", "完成日程 实验1") is False
    assert agenda_plugin._title_matches_text("实验1", "完成日程 实验1") is True
    assert agenda_plugin._title_matches_text("数据结构实验", "取消数据结构实验提醒") is True


# ---- R2-08: PluginContext.send_text raises PluginSendError when adapter missing ----
@pytest.mark.asyncio
async def test_plugin_send_text_raises_when_adapter_missing():
    ctx = PluginContext(None, None, None, SimpleNamespace(get=lambda _p: None), None)
    chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")
    with pytest.raises(PluginSendError):
        await ctx.send_text(chan, "hello")


# ---- R2-06: douyin_watch background channel gate strictly fail-closed ----
@pytest.mark.asyncio
async def test_douyin_bg_channel_gate_requires_enabled_owner(tmp_path):
    db = DB(tmp_path / "dy-gate.db")
    await db.init()
    try:
        chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")

        async def is_owner(actor):
            row = await db.query_one(
                "SELECT is_owner FROM bindings WHERE platform=? AND external_id=?",
                (actor.platform.value, actor.sender_id),
            )
            return bool(row and row["is_owner"])

        ctx = SimpleNamespace(db=db, is_owner=is_owner)
        # Neither owner nor enabled -> blocked (fail-closed)
        assert await dy_plugin._bg_channel_allowed(ctx, chan) is False

        # Owner but channel disabled -> still blocked
        await db.execute("INSERT INTO persons(id,name) VALUES('p1','我')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','owner','p1',1)")
        assert await dy_plugin._bg_channel_allowed(ctx, chan) is False

        # Owner + channel enabled -> allowed
        await db.kv_set(chan.key(), "0")
        assert await dy_plugin._bg_channel_allowed(ctx, chan) is True

        # Revoked owner -> blocked again
        await db.execute("UPDATE bindings SET is_owner=0 WHERE platform='qqbot' AND external_id='owner'")
        assert await dy_plugin._bg_channel_allowed(ctx, chan) is False
    finally:
        await db.close()


# ---- R2-09: douyin_streak aborts before send if Shanghai midnight crossed ----
@pytest.mark.asyncio
async def test_douyin_streak_aborts_when_crossing_shanghai_midnight(tmp_path):
    tz = local_tz()
    ts_before = datetime(2026, 12, 10, 23, 59, 55, tzinfo=tz).timestamp()
    ts_after = datetime(2026, 12, 11, 0, 0, 5, tzinfo=tz).timestamp()
    # First wall() call is 23:59:55 (start of renew_once); subsequent calls jump past midnight
    clock_ticks = [ts_before, ts_after, ts_after, ts_after]

    def wall():
        return clock_ticks.pop(0) if len(clock_ticks) > 1 else clock_ticks[0]

    dec10_start = int(datetime(2026, 12, 10, 0, 0, 0, tzinfo=tz).timestamp())
    due_data = json.dumps({
        "flame_infos": [{"days": 100, "start": dec10_start, "end": dec10_start + 86400, "level": "gray|normal", "state": 2}],
        "update_time_ms": (dec10_start - 3600) * 1000,
    })

    class MidnightCDP:
        def __init__(self):
            self.sent = False

        async def list_targets(self):
            return [{"type": "page", "url": "https://www.douyin.com/chat", "webSocketDebuggerUrl": "ws://fake"}]

        async def evaluate(self, target, expression):
            return {
                "pageState": "authenticated",
                "headerCount": 1,
                "convId": "0:1:222:111",
                "creatorUid": "111",
                "ownerSecUid": "sec-owner",
                "peerSecUid": "sec-peer",
                "headerTitle": "好友",
                "sortOrder": "10",
                "consecutiveChatData": due_data,
                "editor": {"x": 100, "y": 200, "obscured": False, "isEmpty": True},
            }

        async def click_and_send_text(self, *args, **kwargs):
            self.sent = True

    cdp = MidnightCDP()
    cfg = StreakTargetConfig(
        conv_id="0:1:222:111",
        owner_uid="111",
        owner_sec_uid="sec-owner",
        peer_sec_uid="sec-peer",
        display_title="好友",
        state_file=tmp_path / "streak.json",
        auto_send_enabled=True,
    )
    svc = DouyinStreakService(cdp, cfg, wall=wall)
    res = await svc.renew_once()
    assert res["status"] == "unavailable"
    assert cdp.sent is False


# ---- R2-11 & R2-12: MemoryConsolidator recall race & >8000-char overflow preservation ----
@pytest.mark.asyncio
async def test_consolidator_discards_recalled_message_and_keeps_overflow_unconsolidated(tmp_path):
    db = DB(tmp_path / "cons.db")
    await db.init()
    try:
        vec = VectorStore("test", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        store = MemoryStore(db, vec)
        chan = "qqbot:private:u1"
        await db.kv_set(chan, "0")
        await db.execute("INSERT INTO persons(id,name) VALUES('p1','测试')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','u1','p1',1)")

        # Case 1 (R2-11): Message is recalled while LLM summary is in flight -> summary discarded
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,consolidated_at,recalled_at) "
            "VALUES('m-recall',?,'user','我其实不喜欢咖啡','u1','测试','[]',1000.0,0,0)",
            (chan,),
        )

        class RecallDuringLLM:
            mock = False
            base_url = "http://fake/v1"
            api_key = "k"

            async def chat(self, messages, **kwargs):
                await db.execute("UPDATE messages SET recalled_at=1005.0 WHERE id='m-recall'")
                return json.dumps([{"content": "测试不喜欢咖啡", "subject": "饮食", "importance": 0.8}], ensure_ascii=False)

        cons1 = MemoryConsolidator(db, store, RecallDuringLLM())
        stats1 = await cons1.run_consolidation()
        assert stats1["summarized"] == 0
        mem_rows = await db.query("SELECT * FROM memories WHERE kind='semantic'")
        assert mem_rows == []

        # Case 2 (R2-12): Two 5000-char user messages (>8000 total) -> second stays unconsolidated
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,consolidated_at,recalled_at) "
            "VALUES('m-big-1',?,'user',?,'u1','测试','[]',2000.0,0,0)",
            (chan, "第一段长文本" + "A" * 5000),
        )
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,consolidated_at,recalled_at) "
            "VALUES('m-big-2',?,'user',?,'u1','测试','[]',2001.0,0,0)",
            (chan, "第二段长文本" + "B" * 5000),
        )

        class SummaryLLM:
            mock = False
            base_url = "http://fake/v1"
            api_key = "k"

            async def chat(self, messages, **kwargs):
                prompt = messages[-1]["content"]
                if "第一段长文本" in prompt:
                    return json.dumps([{"content": "记录了第一段", "subject": "段1", "importance": 0.7}], ensure_ascii=False)
                return json.dumps([{"content": "记录了第二段", "subject": "段2", "importance": 0.7}], ensure_ascii=False)

        cons2 = MemoryConsolidator(db, store, SummaryLLM())
        stats2 = await cons2.run_consolidation()
        assert stats2["summarized"] == 1
        m1 = await db.query_one("SELECT consolidated_at FROM messages WHERE id='m-big-1'")
        m2 = await db.query_one("SELECT consolidated_at FROM messages WHERE id='m-big-2'")
        assert float(m1["consolidated_at"]) > 0
        assert float(m2["consolidated_at"]) == 0
        mem1 = await db.query_one("SELECT source_message_id FROM memories WHERE subject='段1'")
        assert mem1 is not None and "m-big-2" not in str(mem1["source_message_id"])

        # Next pass picks up m-big-2 cleanly
        stats3 = await cons2.run_consolidation()
        assert stats3["summarized"] == 1
        m2_after = await db.query_one("SELECT consolidated_at FROM messages WHERE id='m-big-2'")
        assert float(m2_after["consolidated_at"]) > 0
    finally:
        await db.close()


# ---- R3-03: Legacy reading_discussions (person_id='') MUST NOT leak to another owner ----
@pytest.mark.asyncio
async def test_coread_legacy_empty_person_id_does_not_leak_across_owners(tmp_path, monkeypatch):
    from botheart import config
    db = DB(tmp_path / "coread-iso.db")
    await db.init()
    try:
        monkeypatch.setattr(config.settings, "reading_enabled", True)
        await ar_plugin._ensure_discussion_table(db)
        # Legacy discussion with empty person_id from old owner A
        await db.execute(
            "INSERT INTO reading_discussions(person_id,reflection_id,topic,owner_view,synthesis,open_question,created_at) "
            "VALUES('','ref-1','理想国','旧主人A的私密观点','旧主人A的总结','',100.0)"
        )
        # New owner B
        await db.execute("INSERT INTO persons(id,name) VALUES('owner-B','新主人B')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','b1','owner-B',1)")

        class _Store:
            async def list_reflections(self, limit=5, decision=None):
                return [{"id": "ref-1", "topic": "理想国", "question": "什么是正义", "answer": "思考中", "decision": "adopt"}]

        class _Reading:
            catalog = {}
            store = _Store()

            async def search_adopted_reflections(self, q, limit=5):
                return await self.store.list_reflections(limit=limit)

        chan_b = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="b1")
        msg_b = ChatMessage(platform=Platform.QQBOT, channel=chan_b, sender_id="b1", sender_name="B")

        async def _is_owner(_m):
            return True

        ctx_b = SimpleNamespace(db=db, msg=msg_b, is_owner=_is_owner, orchestrator=SimpleNamespace(reading=_Reading()))
        res = json.loads(await ar_plugin._autonomous_reading(ctx_b, action="share_card", question="理想国"))
        assert res["card"]["previous_discussions"] == []

        # Unbound actor cannot read/write discussions
        chan_u = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="unknown")
        msg_u = ChatMessage(platform=Platform.QQBOT, channel=chan_u, sender_id="unknown", sender_name="?")
        ctx_u = SimpleNamespace(db=db, msg=msg_u, is_owner=_is_owner, orchestrator=SimpleNamespace(reading=_Reading()))
        res_u = json.loads(await ar_plugin._autonomous_reading(ctx_u, action="share_card", question="理想国"))
        assert "error" in res_u
    finally:
        await db.close()


# ---- R3-02: click_and_send_text enforces strict 'ok' guard and refuses unguarded Enter fallback ----
@pytest.mark.asyncio
async def test_douyin_click_and_send_text_rejects_missing_or_mismatched_conv():
    from botheart.douyin_recovery_chrome import AiohttpCDPClient

    class _MockChromeCDP(AiohttpCDPClient):
        def __init__(self, responses):
            super().__init__("http://127.0.0.1:9999")
            self.responses = list(responses)
            self.commands_sent = []

        async def evaluate(self, target, expression):
            return self.responses.pop(0)

        async def _send_cdp_commands(self, target, commands):
            self.commands_sent.append(commands)

    # conv_missing before typing -> must raise immediately without typing
    cdp1 = _MockChromeCDP(["conv_missing"])
    with pytest.raises(RuntimeError, match="conv_missing"):
        await cdp1.click_and_send_text("ws://fake", 10.0, 20.0, "1", expected_conv_id="0:1:2:1")
    assert cdp1.commands_sent == []

    # conv_mismatch inside atomic publish_js -> must raise and NOT send Enter key
    cdp2 = _MockChromeCDP(["ok", {"ok": True, "x": 15.0, "y": 25.0}, "conv_mismatch"])
    with pytest.raises(RuntimeError, match="conv_mismatch"):
        await cdp2.click_and_send_text("ws://fake", 10.0, 20.0, "1", expected_conv_id="0:1:2:1")
    assert len(cdp2.commands_sent) == 1  # only typing, zero Enter key

    # no_btn when expected_conv_id is set -> must refuse unguarded Enter fallback
    cdp3 = _MockChromeCDP(["ok", {"ok": True, "x": 15.0, "y": 25.0}, "no_btn"])
    with pytest.raises(RuntimeError, match="Enter fallback"):
        await cdp3.click_and_send_text("ws://fake", 10.0, 20.0, "1", expected_conv_id="0:1:2:1")
    assert len(cdp3.commands_sent) == 1

    # R5-02 & R6-01: pre_check ok, but focus/readiness check returns false/bare True/missing coords -> ZERO mouse clicks or insertText!
    class _RecordingMockCDP(_MockChromeCDP):
        def __init__(self, responses):
            super().__init__(responses)
            self.expressions = []

        async def evaluate(self, target, expression):
            self.expressions.append(expression)
            return await super().evaluate(target, expression)

    cdp4 = _RecordingMockCDP(["ok", {"ok": False, "reason": "editor_obscured"}])
    with pytest.raises(RuntimeError, match="editor_obscured"):
        await cdp4.click_and_send_text("ws://fake", 10.0, 20.0, "1", expected_conv_id="0:1:2:1")
    assert cdp4.commands_sent == []
    # Verify generated focus_and_locate_js never calls .click(), checks elementFromPoint on exact coords, and rejects ancestor hits
    focus_js_expr = cdp4.expressions[1]
    assert ".click()" not in focus_js_expr
    assert "elementFromPoint(cx, cy)" in focus_js_expr
    assert "activeElement" in focus_js_expr
    assert "hit.contains(u.ed)" not in focus_js_expr
    assert "hit === u.ed || u.ed.contains(hit)" in focus_js_expr

    # R6-01: bare True MUST be rejected (no stale coordinate fallback)
    cdp_bare = _MockChromeCDP(["ok", True])
    with pytest.raises(RuntimeError, match="focus/readiness"):
        await cdp_bare.click_and_send_text("ws://fake", 10.0, 20.0, "1", expected_conv_id="0:1:2:1")
    assert cdp_bare.commands_sent == []

    # R6-01: {"ok": True} without coordinates MUST be rejected
    cdp_nocoord = _MockChromeCDP(["ok", {"ok": True}])
    with pytest.raises(RuntimeError, match="focus/readiness"):
        await cdp_nocoord.click_and_send_text("ws://fake", 10.0, 20.0, "1", expected_conv_id="0:1:2:1")
    assert cdp_nocoord.commands_sent == []

    # R6-01: verified fresh coords are used verbatim in mouse CDP commands (not stale 10.0/20.0)
    cdp_ok = _MockChromeCDP(["ok", {"ok": True, "x": 140.0, "y": 320.0}, "clicked_btn"])
    await cdp_ok.click_and_send_text("ws://fake", 10.0, 20.0, "1", expected_conv_id="0:1:2:1")
    assert len(cdp_ok.commands_sent) == 1
    mouse_ev = cdp_ok.commands_sent[0][0][1]
    assert mouse_ev["x"] == 140.0 and mouse_ev["y"] == 320.0

    # R5-07: browser date_check_failed fails closed with MidnightCrossedBeforePublish
    from botheart.douyin_recovery_chrome import MidnightCrossedBeforePublish
    cdp5 = _MockChromeCDP(["ok", {"ok": True, "x": 15.0, "y": 25.0}, "date_check_failed"])
    with pytest.raises(MidnightCrossedBeforePublish):
        await cdp5.click_and_send_text("ws://fake", 10.0, 20.0, "1", expected_conv_id="0:1:2:1")


# ---- R3-09: YSU patrol with 9 new grades only marks the 8 shown grades as seen; manual patrol doesn't consume ----
@pytest.mark.asyncio
async def test_ysu_patrol_caps_seen_to_shown_grades_and_manual_does_not_consume(tmp_path, monkeypatch):
    from botheart.config import settings as cfg
    from botheart.plugins.builtin import ysu as ysu_plugin

    db = DB(tmp_path / "ysu-r309.db")
    await db.init()
    try:
        owner_key = "qqbot:private:owner"
        monkeypatch.setattr(cfg, "ysu_owner_channel", owner_key)
        ysu_plugin._auth_paused = False
        await db.execute("INSERT INTO persons(id,name) VALUES('p1','我')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','owner','p1',1)")
        await db.kv_set(owner_key, "0")
        await db.kv_set(ysu_plugin._KV_PATROL_SEEN_GRADES, json.dumps(["2026-2027-1 旧课 · 成绩 90 · 学分 2.0 · 绩点 4.0"], ensure_ascii=False))

        nine_grades = "\n".join(
            f"2026-2027-1 课程{i} · 成绩 {90 + i % 10} · 学分 2.0 · 绩点 4.0" for i in range(1, 10)
        )
        sent: list[str] = []

        async def _send(_ch, text):
            sent.append(text)

        async def _is_owner(_actor):
            return True

        async def _fake_query(_q, args):
            if args == "grades":
                return f"成绩 · 全部学期 · 第 1 页\n{nine_grades}"
            if args == "ecard":
                return "校园一卡通余额 80.00 元 · 状态 正常"
            return "空调用电概览\n宿舍空调 · 剩余 50.00 kWh · 今日 1.00 kWh · 单价 0.52 元/kWh"

        monkeypatch.setattr(ysu_plugin, "_query_result", _fake_query)
        ctx = SimpleNamespace(db=db, send_text=_send, is_owner=_is_owner)

        # Manual patrol (notify=False) must NOT consume _KV_PATROL_SEEN_GRADES
        manual_res = await ysu_plugin.run_campus_patrol(ctx, owner_key, now=1_800_000_000.0, force=True, notify=False)
        assert manual_res["status"] == "ok" and len(manual_res["alerts"]) == 1
        seen_after_manual = json.loads(await db.kv_get(ysu_plugin._KV_PATROL_SEEN_GRADES))
        assert len(seen_after_manual) == 1

        # Background patrol round 1 sends first 8 grades and leaves the 9th unseen
        r1 = await ysu_plugin.run_campus_patrol(ctx, owner_key, now=1_800_000_000.0, force=False, notify=True)
        assert r1["status"] == "ok" and len(sent) == 1
        assert "课程1" in sent[0] and "课程8" in sent[0] and "课程9" not in sent[0]
        seen_after_r1 = json.loads(await db.kv_get(ysu_plugin._KV_PATROL_SEEN_GRADES))
        assert not any("课程9" in line for line in seen_after_r1)

        # Background patrol round 2 delivers the remaining 9th grade!
        r2 = await ysu_plugin.run_campus_patrol(ctx, owner_key, now=1_800_000_000.0 + 5 * 3600, force=False, notify=True)
        assert r2["status"] == "ok" and len(sent) == 2
        assert "课程9" in sent[1]
    finally:
        ysu_plugin._auth_paused = False
        await db.close()


# ---- R3-12: GitHub missing target channel after baseline preserves retry eligibility & ETag ----
@pytest.mark.asyncio
async def test_github_missing_notify_channel_does_not_swallow_events_or_etag(tmp_path, monkeypatch):
    import contextlib
    from botheart.config import settings as cfg

    db = DB(tmp_path / "gh-r312.db")
    await db.init()
    await db.conn.executescript(gh_plugin._SCHEMA)
    await db.conn.commit()
    try:
        repo = "demo/app"
        await db.kv_set(f"github:ci_baseline:{repo}", "1")
        monkeypatch.setattr(cfg, "github_notify_channel", "")

        class _Guard:
            @contextlib.asynccontextmanager
            async def request(self, *_a, **_kw):
                yield

        class _Resp:
            def __init__(self, data, etag):
                self.status = 200
                self._data = data
                self.headers = {"ETag": etag}

            async def json(self):
                return self._data

            def raise_for_status(self):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

        class _Sess:
            def __init__(self, data, etag):
                self._resp = _Resp(data, etag)

            def get(self, *_a, **_kw):
                return self._resp

        sent: list[str] = []

        async def _send(_ch, text):
            sent.append(text)

        ctx = SimpleNamespace(db=db, guardrails=_Guard(), send_text=_send)
        payload = {
            "workflow_runs": [{
                "id": 9001, "name": "Build", "head_branch": "main", "conclusion": "failure",
                "html_url": "https://github.com/demo/app/actions/runs/9001", "head_commit": {"message": "boom"},
            }]
        }
        # Channel missing -> NOT sent, NOT marked seen, ETag NOT advanced
        assert await gh_plugin._poll_ci_failures(ctx, _Sess(payload, '"etag-9001"'), repo) == []
        assert await db.kv_get(f"github:ci_etag:{repo}") is None
        assert await db.query_one("SELECT 1 FROM github_ci_seen WHERE run_id=9001") is None

        # Channel restored -> delivered and ETag saved
        monkeypatch.setattr(cfg, "github_notify_channel", "qqbot:private:owner")
        alerts = await gh_plugin._poll_ci_failures(ctx, _Sess(payload, '"etag-9001"'), repo)
        assert len(alerts) == 1 and alerts[0]["run_id"] == 9001
        assert await db.kv_get(f"github:ci_etag:{repo}") == '"etag-9001"'
    finally:
        await db.close()


# ---- R3-15: CASReauthentication.refresh_captcha works within 30-min login cooldown, rejects idle ----
@pytest.mark.asyncio
async def test_ysu_refresh_captcha_bypasses_login_cooldown_in_captcha_state_only(tmp_path):
    from botheart.ysu.reauth import CASReauthentication

    cred = tmp_path / "cred.enc"
    cred.write_bytes(b"dummy")
    auth = CASReauthentication(tmp_path / "cookies.json", cred)

    starts = 0

    def _fake_start():
        nonlocal starts
        starts += 1
        return {"state": "captcha", "id": f"cap-{starts}", "image": "data:image/png;base64,AA=="}

    auth._start = _fake_start
    # Calling refresh_captcha in 'idle' state must NOT start a login
    idle_res = await auth.refresh_captcha()
    assert idle_res["state"] == "idle" and starts == 0

    # Normal start enters 'captcha' and sets 30-min next_attempt
    await auth.start()
    if auth.task is not None:
        await auth.task
    assert auth.view["state"] == "captcha" and auth.view["id"] == "cap-1"

    # Immediate refresh_captcha succeeds despite 30-min next_attempt!
    await auth.refresh_captcha()
    if auth.task is not None:
        await auth.task
    assert auth.view["state"] == "captcha" and auth.view["id"] == "cap-2"


# ---- R3-18: Rescheduling an agenda event with reminder_rules validates via event dict ----
@pytest.mark.asyncio
async def test_agenda_reschedule_with_reminder_rules_validates_without_typeerror(tmp_path):
    db = DB(tmp_path / "ag-r318.db")
    await db.init()
    try:
        tz = local_tz()
        chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")
        await db.kv_set(chan.key(), "0")
        sched = SchedulerService(db, SimpleNamespace(get=lambda _p: None))

        old_dt = datetime(2026, 12, 20, 14, 0, tzinfo=tz)
        new_ok_dt = datetime(2026, 12, 22, 16, 0, tzinfo=tz)
        new_bad_dt = datetime(2026, 12, 22, 8, 30, tzinfo=tz)
        ev = {
            "id": "ev-1",
            "title": "期末答辩",
            "starts_at": old_dt.isoformat(),
            "minutes": 30,
            "reminder_rules": [{"from_days_before": 0, "to_days_before": 0, "clock": "09:00", "text": "准备答辩"}],
            "created_by": "owner",
        }
        await db.kv_set(
            f"agenda:personal:{chan.key()}",
            json.dumps({"events": {"ev-1": ev}, "pending": {}}, ensure_ascii=False),
        )
        msg_bad = ChatMessage(
            platform=Platform.QQBOT,
            channel=chan,
            sender_id="owner",
            sender_name="我",
            raw_text="把期末答辩改到12月22日早上8点30分",
            timestamp=datetime(2026, 12, 12, 10, 0, tzinfo=tz).timestamp(),
        )
        msg_ok = ChatMessage(
            platform=Platform.QQBOT,
            channel=chan,
            sender_id="owner",
            sender_name="我",
            raw_text="把期末答辩改到12月22日下午4点",
            timestamp=datetime(2026, 12, 12, 10, 0, tzinfo=tz).timestamp(),
        )

        async def _is_owner(_m):
            return True

        # Invalid reschedule (08:30 <= 09:00 same-day rule) cleanly returns validation error
        ctx_bad = SimpleNamespace(db=db, scheduler=sched, msg=msg_bad, is_owner=_is_owner)
        res_bad = await agenda_plugin.agenda(ctx_bad, action="update", event_id="ev-1", starts_at=new_bad_dt.isoformat())
        assert "error" in res_bad

        # Valid reschedule (16:00 > 09:00 same-day rule) succeeds without TypeError
        ctx_ok = SimpleNamespace(db=db, scheduler=sched, msg=msg_ok, is_owner=_is_owner)
        res_ok = await agenda_plugin.agenda(ctx_ok, action="update", event_id="ev-1", starts_at=new_ok_dt.isoformat())
        assert "error" not in res_ok
        assert res_ok["changed"] is True
        assert res_ok["event"]["starts_at"] == new_ok_dt.isoformat()
    finally:
        await db.close()


# ---- R3-20: Single >8000-char user message consolidates progressively without truncating & losing tail ----
@pytest.mark.asyncio
async def test_consolidator_chunks_single_oversized_message_without_losing_tail(tmp_path):
    db = DB(tmp_path / "cons-r320.db")
    await db.init()
    try:
        vec = VectorStore("test", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        store = MemoryStore(db, vec)
        chan = "qqbot:private:u1"
        await db.kv_set(chan, "0")
        await db.execute("INSERT INTO persons(id,name) VALUES('p1','测试')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','u1','p1',1)")

        huge = "头部内容" + ("X" * 8200) + "尾部关键信息"
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,consolidated_at,recalled_at) "
            "VALUES('m-huge',?,'user',?,'u1','测试','[]',3000.0,0,0)",
            (chan, huge),
        )
        seen_prompts: list[str] = []

        class _ChunkLLM:
            mock = False
            base_url = "http://fake/v1"
            api_key = "k"

            async def chat(self, messages, **kwargs):
                p = messages[-1]["content"]
                seen_prompts.append(p)
                if "头部内容" in p:
                    return json.dumps([{"content": "头段总结", "subject": "头段", "importance": 0.7}], ensure_ascii=False)
                if "尾部关键信息" in p:
                    return json.dumps([{"content": "尾段总结", "subject": "尾段", "importance": 0.7}], ensure_ascii=False)
                return "[]"

        cons = MemoryConsolidator(db, store, _ChunkLLM())
        # Pass 1: summarizes head chunk, keeps message unconsolidated
        s1 = await cons.run_consolidation()
        assert s1["summarized"] == 1
        row1 = await db.query_one("SELECT consolidated_at FROM messages WHERE id='m-huge'")
        assert float(row1["consolidated_at"]) == 0

        # Pass 2: summarizes tail chunk containing "尾部关键信息" and marks message consolidated
        s2 = await cons.run_consolidation()
        assert s2["summarized"] == 1
        row2 = await db.query_one("SELECT consolidated_at FROM messages WHERE id='m-huge'")
        assert float(row2["consolidated_at"]) > 0
        assert any("尾部关键信息" in p for p in seen_prompts)
    finally:
        await db.close()


# ---- R4-01: Trash-restored messages (restored_at > 0) & deleted assistant context MUST NOT produce memories ----
@pytest.mark.asyncio
async def test_consolidator_skips_restored_messages_and_deleted_assistant_context(tmp_path):
    db = DB(tmp_path / "cons-r401.db")
    await db.init()
    try:
        vec = VectorStore("test", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        store = MemoryStore(db, vec)
        chan = "qqbot:private:u1"
        await db.kv_set(chan, "0")
        await db.execute("INSERT INTO persons(id,name) VALUES('p1','测试')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','u1','p1',1)")

        # Restored-for-view-only message with explicit "记住" instruction MUST NOT be ingested or summarized
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,consolidated_at,recalled_at,restored_at,archived) "
            "VALUES('m-restored',?,'user','记住我搬去了新地址','u1','测试','[]',1000.0,0,0,1010.0,1)",
            (chan,),
        )
        # Active user message + assistant context deleted mid-LLM-call -> summary must be discarded
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,consolidated_at,recalled_at,restored_at) "
            "VALUES('m-asst',?,'assistant','你是说你喜欢蓝山咖啡吗','self','心','[]',2000.0,0,0,0)",
            (chan,),
        )
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,consolidated_at,recalled_at,restored_at) "
            "VALUES('m-user',?,'user','对的就是那个','u1','测试','[]',2001.0,0,0,0)",
            (chan,),
        )

        class _DeleteAsstLLM:
            mock = False
            base_url = "http://fake/v1"
            api_key = "k"

            async def chat(self, messages, **kwargs):
                await db.execute("DELETE FROM messages WHERE id='m-asst'")
                return json.dumps([{"content": "喜欢蓝山咖啡", "subject": "咖啡", "importance": 0.8}], ensure_ascii=False)

        cons = MemoryConsolidator(db, store, _DeleteAsstLLM())
        stats = await cons.run_consolidation()
        assert stats["ingested"] == 0
        assert stats["summarized"] == 0
        assert await db.query("SELECT * FROM memories") == []
    finally:
        await db.close()


# ---- R4-09: Synthetic person_id_of fallback (no real bindings row) MUST be rejected by autonomous_reading ----
@pytest.mark.asyncio
async def test_coread_rejects_synthetic_person_id_without_real_binding(tmp_path, monkeypatch):
    from botheart import config
    db = DB(tmp_path / "coread-r409.db")
    await db.init()
    try:
        monkeypatch.setattr(config.settings, "reading_enabled", True)

        class _Store:
            async def list_reflections(self, limit=5, decision=None):
                return [{"id": "ref-1", "topic": "理想国", "question": "Q", "answer": "A", "decision": "adopt"}]

        class _Reading:
            catalog = {}
            store = _Store()

            async def search_adopted_reflections(self, q, limit=5):
                return await self.store.list_reflections(limit=limit)

        chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="unbound-owner")
        msg = ChatMessage(platform=Platform.QQBOT, channel=chan, sender_id="unbound-owner", sender_name="我")

        async def _is_owner(_m):
            return True

        async def _synthetic_pid(m):
            return f"{m.platform.value}:{m.sender_id}"

        ctx = SimpleNamespace(
            db=db, msg=msg, is_owner=_is_owner, person_id_of=_synthetic_pid,
            orchestrator=SimpleNamespace(reading=_Reading()),
        )
        res = json.loads(await ar_plugin._autonomous_reading(ctx, action="share_card", question="理想国"))
        assert "error" in res
    finally:
        await db.close()


# ---- R4-10: Multi-number title boundary check blocks '实验1' matching '实验10第1组' ----
def test_agenda_title_boundary_blocks_multi_number_false_match():
    assert agenda_plugin._title_matches_text("实验1", "完成日程 实验10第1组") is False
    assert agenda_plugin._title_matches_text("实验1", "完成日程 实验1第1组") is True
    assert agenda_plugin._title_matches_text("作业一", "取消作业十一第一项") is False
    assert agenda_plugin._title_matches_text("作业一", "取消作业一第一项") is True


# ---- R4-11: AiohttpCDPClient.click_and_send_text aborts with MidnightCrossedBeforePublish ----
@pytest.mark.asyncio
async def test_douyin_cdp_publish_aborts_on_midnight_cross():
    from botheart.douyin_recovery_chrome import AiohttpCDPClient, MidnightCrossedBeforePublish

    tz = local_tz()
    ts_before = datetime(2026, 12, 10, 23, 59, 59, tzinfo=tz).timestamp()
    ts_after = datetime(2026, 12, 11, 0, 0, 1, tzinfo=tz).timestamp()
    ticks = [ts_before, ts_before, ts_after]

    def _wall():
        return ticks.pop(0) if len(ticks) > 1 else ticks[0]

    class _MidnightMockCDP(AiohttpCDPClient):
        def __init__(self):
            super().__init__("http://127.0.0.1:9999", wall=_wall)
            self.eval_calls = 0

        async def evaluate(self, target, expression):
            self.eval_calls += 1
            return "ok" if self.eval_calls == 1 else {"ok": True, "x": 10.0, "y": 20.0}

        async def _send_cdp_commands(self, target, commands):
            pass

    cdp = _MidnightMockCDP()
    with pytest.raises(MidnightCrossedBeforePublish):
        await cdp.click_and_send_text(
            "ws://fake", 10.0, 20.0, "1", expected_conv_id="0:1:2:1", expected_date="2026-12-10"
        )
    assert cdp.eval_calls == 2  # Stopped right before publish_js evaluate!


# ---- R4-12: Oversized message with identical consecutive chunks + non-transient failure still finishes tail ----
@pytest.mark.asyncio
async def test_consolidator_chunk_cursor_progresses_across_identical_chunks_and_permanent_errors(tmp_path):
    db = DB(tmp_path / "cons-r412.db")
    await db.init()
    try:
        vec = VectorStore("test", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        store = MemoryStore(db, vec)
        chan = "qqbot:private:u1"
        await db.kv_set(chan, "0")
        await db.execute("INSERT INTO persons(id,name) VALUES('p1','测试')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','u1','p1',1)")

        # Two identical 8000-char blocks (> body_budget each) + unique tail block -> 3 chunks
        block = "A" * 8000
        huge = block + block + "最终尾部事实"
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,consolidated_at,recalled_at) "
            "VALUES('m-rep',?,'user',?,'u1','测试','[]',4000.0,0,0)",
            (chan, huge),
        )
        calls = 0

        class _IdenticalChunkLLM:
            mock = False
            base_url = "http://fake/v1"
            api_key = "k"

            async def chat(self, messages, **kwargs):
                nonlocal calls
                calls += 1
                p = messages[-1]["content"]
                if calls == 1:
                    raise ValueError("non-transient bad request on chunk 1")
                if "最终尾部事实" in p:
                    return json.dumps([{"content": "提取到尾部事实", "subject": "尾部", "importance": 0.8}], ensure_ascii=False)
                return "[]"

        cons = MemoryConsolidator(db, store, _IdenticalChunkLLM())
        # Pass 1: chunk 1 hits permanent error -> advances cursor so chunk 2 is reachable
        await cons.run_consolidation()
        # Pass 2: chunk 2 (identical text, distinct scope offset) succeeds -> advances to tail
        await cons.run_consolidation()
        # Pass 3: tail chunk with "最终尾部事实" summarizes and finishes message!
        s3 = await cons.run_consolidation()
        assert s3["summarized"] == 1
        row = await db.query_one("SELECT consolidated_at FROM messages WHERE id='m-rep'")
        assert float(row["consolidated_at"]) > 0
    finally:
        await db.close()


# ---- R5-01: Deleting assistant context AFTER consolidation cascades to derived semantic memory ----
@pytest.mark.asyncio
async def test_consolidator_persists_assistant_context_dependency_for_post_forget(tmp_path):
    from botheart.web.api import _memory_ids_by_source_messages

    db = DB(tmp_path / "cons-r501.db")
    await db.init()
    try:
        vec = VectorStore("test", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        store = MemoryStore(db, vec)
        chan = "qqbot:private:u1"
        await db.kv_set(chan, "0")
        await db.execute("INSERT INTO persons(id,name) VALUES('p1','测试')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','u1','p1',1)")
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,consolidated_at,recalled_at,restored_at) "
            "VALUES('m-asst-post',?,'assistant','你是说你喜欢蓝山咖啡吗','self','心','[]',2000.0,0,0,0)",
            (chan,),
        )
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,consolidated_at,recalled_at,restored_at) "
            "VALUES('m-user-post',?,'user','对的就是那个','u1','测试','[]',2001.0,0,0,0)",
            (chan,),
        )

        class _OkLLM:
            mock = False
            base_url = "http://fake/v1"
            api_key = "k"

            async def chat(self, messages, **kwargs):
                return json.dumps([{"content": "喜欢蓝山咖啡", "subject": "咖啡", "importance": 0.8}], ensure_ascii=False)

        cons = MemoryConsolidator(db, store, _OkLLM())
        stats = await cons.run_consolidation()
        assert stats["summarized"] == 1
        # Post-consolidation forget lookup by assistant message ID MUST find the derived memory!
        derived = await _memory_ids_by_source_messages(db, ["m-asst-post"])
        assert len(derived) == 1
    finally:
        await db.close()


# ---- R5-03: Web /api/chat/stream maps orchestrator 'preview' to 'delta' and suppresses 'commit' duplicates ----
@pytest.mark.asyncio
async def test_web_chat_stream_maps_preview_to_delta_and_ignores_commit(monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from botheart.config import settings as cfg
    from botheart.main import _OrchestratorRef
    from botheart.web.api import WebDeps, create_api_router

    monkeypatch.setattr(cfg, "admin_token", "test-admin-tok")

    class _PreviewOrch:
        async def handle_text(self, text, *, on_chunk=None):
            if on_chunk is not None:
                await on_chunk("preview", "第一段")
                await on_chunk("preview", "第二段")
                await on_chunk("commit_tool", "第一段第二段")
            return "第一段第二段"

    app = FastAPI()
    ref = _OrchestratorRef(SimpleNamespace(orchestrator=_PreviewOrch()))
    app.include_router(create_api_router(WebDeps(db=None, llm=None, orchestrator=ref)))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        resp = await client.post(
            "/api/chat/stream",
            headers={"Authorization": "Bearer test-admin-tok"},
            json={"text": "你好"},
        )
        assert resp.status_code == 200
        events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
        deltas = [e["text"] for e in events if e.get("type") == "delta"]
        assert deltas == ["第一段", "第二段"]
        assert not any(e.get("type") in ("preview", "commit", "commit_tool") for e in events)
        assert events[-1] == {"type": "done", "reply": "第一段第二段"}


# ---- R5-04 & R5-05: YSU patrol fallback respects 5-item App sync capacity & per-item KV commit on partial failure ----
@pytest.mark.asyncio
async def test_ysu_patrol_fallback_caps_to_five_and_commits_only_succeeded_items(tmp_path, monkeypatch):
    from botheart.config import settings as cfg
    from botheart.plugins.builtin import ysu as ysu_plugin

    db = DB(tmp_path / "ysu-r504.db")
    await db.init()
    try:
        owner_key = "qqbot:private:owner"
        monkeypatch.setattr(cfg, "ysu_owner_channel", owner_key)
        ysu_plugin._auth_paused = False
        await db.execute("INSERT INTO persons(id,name) VALUES('p1','我')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','owner','p1',1)")
        await db.kv_set(owner_key, "0")
        await db.kv_set(ysu_plugin._KV_PATROL_SEEN_GRADES, json.dumps(["2026-2027-1 旧课 · 成绩 90 · 学分 2.0 · 绩点 4.0"], ensure_ascii=False))

        eight_grades = "\n".join(
            f"2026-2027-1 课程{i} · 成绩 {90 + i % 10} · 学分 2.0 · 绩点 4.0" for i in range(1, 9)
        )

        async def _fail_qq(_ch, _text):
            raise RuntimeError("qq down")

        async def _is_owner(_actor):
            return True

        async def _fake_query(_q, args):
            if args == "grades":
                return f"成绩 · 全部学期 · 第 1 页\n{eight_grades}"
            if args == "ecard":
                return "校园一卡通余额 10.00 元 · 状态 正常"
            return "空调用电概览\n宿舍空调 · 剩余 50.00 kWh · 今日 1.00 kWh · 单价 0.52 元/kWh"

        # Simulate failure specifically on the ecard fallback event while grades succeed
        orig_record = ysu_plugin.record_safe_plugin_event

        async def _partial_record(d, ch, plugin_name, summary, **kw):
            if "一卡通" in summary:
                raise RuntimeError("ecard safe event write failed")
            return await orig_record(d, ch, plugin_name, summary, **kw)

        monkeypatch.setattr(ysu_plugin, "_query_result", _fake_query)
        monkeypatch.setattr(ysu_plugin, "record_safe_plugin_event", _partial_record)
        ctx = SimpleNamespace(db=db, send_text=_fail_qq, is_owner=_is_owner)

        res = await ysu_plugin.run_campus_patrol(ctx, owner_key, now=1_800_000_000.0, force=False, notify=True)
        assert res["status"] == "ok"
        assert res["delivered"] is False  # Partial failure: ecard failed + 4 grades remaining
        # R5-05: Failed ecard alert MUST NOT mark _KV_PATROL_ECARD_ALERT_DATE
        assert await db.kv_get(ysu_plugin._KV_PATROL_ECARD_ALERT_DATE) is None
        # R5-04: Fallback batch capped at 5 items (1 ecard attempted + 4 grades) -> only 4 grades marked seen!
        seen = json.loads(await db.kv_get(ysu_plugin._KV_PATROL_SEEN_GRADES))
        assert len(seen) == 1 + 4
        assert not any("课程5" in line for line in seen)
    finally:
        ysu_plugin._auth_paused = False
        await db.close()


# ---- R5-06: Full-width digits (NFKC) and Chinese zero (零/〇) obey ordinal boundaries ----
def test_agenda_title_boundary_blocks_fullwidth_digits_and_chinese_zero():
    assert agenda_plugin._title_matches_text("实验１", "完成日程 实验１０") is False
    assert agenda_plugin._title_matches_text("实验１", "完成日程 实验10") is False
    assert agenda_plugin._title_matches_text("实验１", "完成日程 实验1") is True
    assert agenda_plugin._title_matches_text("实验一", "完成日程 实验一〇") is False
    assert agenda_plugin._title_matches_text("作业一", "完成日程 作业一零") is False
    assert agenda_plugin._title_matches_text("作业一", "完成日程 作业一") is True


def test_profile_sanitizer_caps_overlong_layers_and_total_sources():
    from botheart.memory.consolidate import _sanitize_generated_profile

    fact_ids = {f"message:m{i}" for i in range(40)}
    raw = {
        "facts": [{"content": f"事实条目{i}", "source_ids": [f"message:m{i}", f"message:m{(i + 1) % 40}"]} for i in range(25)],
        "judgments": [{"content": f"判断条目{i}", "source_ids": [f"message:m{i + 10}"]} for i in range(22)],
        "relationship_notes": [{"content": "重复笔记", "source_ids": ["message:m1"]}, {"content": "重复笔记", "source_ids": ["message:m2"]}],
    }
    cleaned = _sanitize_generated_profile(raw, fact_source_ids=fact_ids)
    assert len(cleaned["facts"]) <= 20
    assert len(cleaned["judgments"]) <= 20
    assert len(cleaned["relationship_notes"]) == 1
    uniq_sources = {
        sid
        for layer in ("facts", "judgments", "relationship_notes")
        for item in cleaned[layer]
        for sid in item["source_ids"]
    }
    assert len(uniq_sources) <= 30

