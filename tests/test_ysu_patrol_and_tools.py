import json
from types import SimpleNamespace

import pytest

from botheart.config import settings
from botheart.core.db import DB
from botheart.core.outbound_history import list_recent_safe_plugin_events
from botheart.plugins.builtin import ysu as ysu_plugin
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform
from botheart.ysu.worker import CAS_LOGIN_REQUIRED


def test_ysu_patrol_parsers():
    assert ysu_plugin.parse_ecard_balance("校园一卡通余额 18.50 元 · 状态 正常") == 18.5
    assert ysu_plugin.parse_ecard_balance("一卡通服务未返回余额。") is None

    meters = ysu_plugin.parse_meter_remaining(
        "空调用电概览\n东区3号楼402空调 · 剩余 11.25 kWh · 今日 2.10 kWh · 单价 0.52 元/kWh\n"
        "东区3号楼402照明 · 剩余 34.00 kWh · 今日 0.80 kWh · 单价 0.52 元/kWh"
    )
    assert meters == [("东区3号楼402空调", 11.25), ("东区3号楼402照明", 34.0)]

    grades = ysu_plugin.parse_grade_lines(
        "成绩 · 全部学期 · 第 1 页\n"
        "2026-2027-1 操作系统 · 成绩 93 · 学分 3.5 · 绩点 4.3\n"
        "2026-2027-1 计算机网络 · 成绩 89 · 学分 3.0 · 绩点 3.9\n"
    )
    assert len(grades) == 2
    assert "操作系统" in grades[0]


@pytest.mark.asyncio
async def test_ysu_readonly_tools_work_on_qq_and_companion_and_reject_others(tmp_path, monkeypatch):
    db = DB(tmp_path / "ysu-tools.db")
    await db.init()
    try:
        owner_chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")
        monkeypatch.setattr(settings, "ysu_owner_channel", owner_chan.key())
        calls = []

        async def fake_query(query, args):
            calls.append(args)
            if args == "ecard":
                return "校园一卡通余额 66.80 元 · 状态 正常"
            if args.startswith("rooms "):
                return "教学课表空档 · 2026-12-12 第 15 周 · 第 3–4 节\n三教201 · B3201 · 80 座"
            return "教务学分与绩点\n初次绩点 3.85"

        monkeypatch.setattr(ysu_plugin, "_query_result", fake_query)

        async def is_owner(m):
            return m.sender_id in ("owner", "app-device")

        # Companion App paired with owner QQ works
        app_chan = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="app-device")
        app_msg = ChatMessage(platform=Platform.COMPANION, channel=app_chan, sender_id="app-device",
                              sender_name="我", paired_qq=owner_chan)
        app_ctx = SimpleNamespace(db=db, msg=app_msg, is_owner=is_owner)

        res = json.loads(await ysu_plugin.campus_info_tool(app_ctx, kind="ecard"))
        assert res["kind"] == "ecard" and "66.80" in res["result"]

        rooms = json.loads(await ysu_plugin.empty_rooms_tool(app_ctx, building_code="B3", day="2026-12-12", sections="3-4"))
        assert "三教201" in rooms["result"]
        assert "rooms B3 2026-12-12 3-4" in calls

        # Stranger rejected
        stranger_chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="other")
        stranger_msg = ChatMessage(platform=Platform.QQBOT, channel=stranger_chan, sender_id="other", sender_name="路人")
        stranger_ctx = SimpleNamespace(db=db, msg=stranger_msg, is_owner=is_owner)
        denied = json.loads(await ysu_plugin.campus_info_tool(stranger_ctx, kind="gpa"))
        assert "error" in denied
    finally:
        ysu_plugin._auth_paused = False
        await db.close()


@pytest.mark.asyncio
async def test_campus_patrol_alerts_low_balances_and_new_grades_without_spam(tmp_path, monkeypatch):
    db = DB(tmp_path / "ysu-patrol.db")
    await db.init()
    try:
        owner_key = "qqbot:private:owner"
        monkeypatch.setattr(settings, "ysu_owner_channel", owner_key)
        ysu_plugin._auth_paused = False

        sent_texts: list[str] = []
        fail_send = False

        async def send_text(channel, text):
            if fail_send:
                raise RuntimeError("qq send offline")
            sent_texts.append(text)

        async def is_owner(actor):
            row = await db.query_one(
                "SELECT is_owner FROM bindings WHERE platform=? AND external_id=?",
                (actor.platform.value, actor.sender_id),
            )
            return bool(row and row["is_owner"])

        ctx = SimpleNamespace(db=db, send_text=send_text, is_owner=is_owner)

        state = {
            "ecard": "校园一卡通余额 12.40 元 · 状态 正常",
            "meter": "空调用电概览\n宿舍空调 · 剩余 9.50 kWh · 今日 1.50 kWh · 单价 0.52 元/kWh",
            "grades": "成绩 · 全部学期 · 第 1 页\n2026-2027-1 操作系统 · 成绩 93 · 学分 3.5 · 绩点 4.3",
        }

        async def fake_query(query, args):
            return state[args]

        monkeypatch.setattr(ysu_plugin, "_query_result", fake_query)

        # Disabled / non-owner channel must be rejected before querying campus API
        r0 = await ysu_plugin.run_campus_patrol(ctx, owner_key, now=1_796_000_000.0, force=False)
        assert r0["status"] == "disabled"
        assert sent_texts == []

        await db.execute("INSERT INTO persons(id,name) VALUES('p-owner','我')")
        await db.execute(
            "INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','owner','p-owner',1)"
        )
        await db.kv_set(owner_key, "0")

        # Round 1: low ecard + low meter alert sent; grades baseline established silently
        r1 = await ysu_plugin.run_campus_patrol(ctx, owner_key, now=1_796_000_000.0, force=False)
        assert r1["status"] == "ok"
        assert len(sent_texts) == 1
        assert "一卡通低余额预警" in sent_texts[0]
        assert "宿舍低电量预警" in sent_texts[0]
        assert "新成绩" not in sent_texts[0]

        # Round 2 (same day, 5h later): no duplicate balance/meter alert, no new grades
        r2 = await ysu_plugin.run_campus_patrol(ctx, owner_key, now=1_796_000_000.0 + 5 * 3600, force=False)
        assert r2["status"] == "ok" and r2["alerts"] == []
        assert len(sent_texts) == 1

        # Round 3 (new grade arrives!): broadcasts new grade via QQ without duplicate safe_event
        state["grades"] += "\n2026-2027-1 编译原理 · 成绩 95 · 学分 3.0 · 绩点 4.5"
        r3 = await ysu_plugin.run_campus_patrol(ctx, owner_key, now=1_796_000_000.0 + 10 * 3600, force=False)
        assert r3["status"] == "ok" and len(r3["alerts"]) == 1
        assert "编译原理" in sent_texts[-1]
        events_ok = await list_recent_safe_plugin_events(db, [owner_key], since_ts=0, limit=5)
        assert events_ok == []

        # Round 3b: when QQ send fails, falls back to safe plugin event for Companion sync
        fail_send = True
        state["grades"] += "\n2026-2027-1 计算机网络 · 成绩 96 · 学分 3.0 · 绩点 4.6"
        r3b = await ysu_plugin.run_campus_patrol(ctx, owner_key, now=1_796_000_000.0 + 15 * 3600, force=False)
        assert r3b["status"] == "ok" and len(r3b["alerts"]) == 1
        events = await list_recent_safe_plugin_events(db, [owner_key], since_ts=0, limit=5)
        assert any("计算机网络" in ev["summary"] for ev in events)
        fail_send = False

        # CAS expired pauses future patrols
        state["ecard"] = CAS_LOGIN_REQUIRED
        r4 = await ysu_plugin.run_campus_patrol(ctx, owner_key, now=1_796_000_000.0 + 20 * 3600, force=False)
        assert r4["status"] == "auth_failed"
        assert ysu_plugin._auth_paused is True
        r5 = await ysu_plugin.run_campus_patrol(ctx, owner_key, now=1_796_000_000.0 + 25 * 3600, force=False)
        assert r5["status"] == "auth_paused"
    finally:
        ysu_plugin._auth_paused = False
        await db.close()
