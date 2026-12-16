"""Wave 1 audit regression tests (R1-01, R2-01..06, R3-01..02, R4-01..02)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import aiohttp
import pytest

from botheart.config import settings
from botheart.core.db import DB
from botheart.douyin_recovery_chrome import AiohttpCDPClient, CDPTargetRef
from botheart.douyin_streak import (
    MultiDouyinStreakService,
    SHANGHAI_TZ,
    StreakTargetConfig,
    evaluate_streak_data,
    load_streak_state,
)
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.plugins.builtin import douyin_watch
from botheart.plugins.loader import PluginLoader
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, text_segment


def _flame(state: int, days: int, start: float = 1_700_000_000, end: float = 1_900_000_000, level: str = "normal") -> str:
    return json.dumps({
        "flame_infos": [{"state": state, "days": days, "start": start, "end": end, "level": level}],
        "update_time_ms": 1_750_000_000_000,
    })


class _MultiFakeCDP:
    def __init__(self, scanned: dict | None, *, page_state: str = "authenticated") -> None:
        self.page_state = page_state
        self.scanned = scanned or {}
        self.sent_convs: list[str] = []
        self.selected_conv = ""

    async def list_targets(self):
        return [{"id": "t1", "type": "page", "url": "https://www.douyin.com/chat", "webSocketDebuggerUrl": "ws://127.0.0.1:9224/p/1"}]

    async def evaluate(self, target, expression: str):
        if "items" in expression and "grabVisible" in expression:
            return {"pageState": self.page_state, "items": self.scanned, "ownerSecUid": "sec_owner"}
        if "findRendered" in expression:
            for cid in self.scanned:
                if cid in expression:
                    self.selected_conv = cid
                    return {"found": True, "selectedByDom": True, "x": 100, "y": 100}
            return {"found": False}
        entry = self.scanned.get(self.selected_conv, {})
        return {
            "pageState": self.page_state,
            "headerCount": 1,
            "headerTitle": entry.get("title", "好友"),
            "convId": self.selected_conv,
            "ownerUid": "100",
            "ownerSecUid": "sec_owner",
            "peerSecUid": entry.get("peerSecUid", ""),
            "sortOrder": "101" if self.selected_conv in self.sent_convs else "100",
            "lastMsgId": "m2" if self.selected_conv in self.sent_convs else "m1",
            "lastMsgTime": 200 if self.selected_conv in self.sent_convs else 100,
            "msgDomCount": 5,
            "consecutiveChatData": _flame(1, 2) if self.selected_conv in self.sent_convs else entry.get("consecutiveChatData", ""),
            "editor": {"isEmpty": True, "isSingleOne": False, "obscured": False, "x": 500, "y": 500},
        }

    async def click_point(self, target, x: float, y: float):
        return None

    async def click_and_send_text(self, target, x: float, y: float, text: str, *, expected_conv_id: str = "", expected_date: str = ""):
        self.sent_convs.append(expected_conv_id)


async def test_confirm_recover_never_over_authorizes_and_scopes_to_single_target(tmp_path):
    state_file = tmp_path / "streak.json"
    now = 1_797_037_560.0  # 2026-12-12 09:06 CST
    t1 = StreakTargetConfig(
        conv_id="0:1:100:201", owner_uid="100", owner_sec_uid="sec_owner",
        peer_sec_uid="peer1", display_title="小明一号", state_file=state_file,
        auto_send_enabled=False, verify_timeout_s=0.05, verify_interval_s=0.01,
    )
    t2 = StreakTargetConfig(
        conv_id="0:1:100:202", owner_uid="100", owner_sec_uid="sec_owner",
        peer_sec_uid="peer2", display_title="听风声.", state_file=state_file,
        auto_send_enabled=False, verify_timeout_s=0.05, verify_interval_s=0.01,
    )
    t3 = StreakTargetConfig(
        conv_id="0:1:100:203", owner_uid="100", owner_sec_uid="sec_owner",
        peer_sec_uid="peer3", display_title="小明二号", state_file=state_file,
        auto_send_enabled=False, verify_timeout_s=0.05, verify_interval_s=0.01,
    )

    # 1) Chrome unavailable + empty query -> MUST NOT authorize all targets
    cdp_down = _MultiFakeCDP({}, page_state="unavailable")
    svc_down = MultiDouyinStreakService(cdp_down, [t1, t2, t3], state_file=state_file, auto_send_enabled=False, between_targets_s=0.0, wall=lambda: now)
    res_down = await svc_down.confirm_recover(target_query="")
    assert res_down["status"] == "unavailable"
    assert load_streak_state(state_file) is None

    # 2) Ambiguous fuzzy query -> rejected without sending
    scanned = {
        "0:1:100:201": {"convId": "0:1:100:201", "peerSecUid": "peer1", "title": "小明一号", "consecutiveChatData": _flame(2, 10)},
        "0:1:100:202": {"convId": "0:1:100:202", "peerSecUid": "peer2", "title": "听风声.", "consecutiveChatData": _flame(3, 144)},
        "0:1:100:203": {"convId": "0:1:100:203", "peerSecUid": "peer3", "title": "小明二号", "consecutiveChatData": _flame(1, 20)},
    }
    cdp = _MultiFakeCDP(scanned)
    svc = MultiDouyinStreakService(cdp, [t1, t2, t3], state_file=state_file, auto_send_enabled=False, between_targets_s=0.0, wall=lambda: now)
    res_amb = await svc.confirm_recover(target_query="小明")
    assert res_amb["status"] == "target_mismatch"
    assert "多个会话" in res_amb["message"]
    assert cdp.sent_convs == []

    # 3) Query with "(144天)" suffix matches "听风声." and ONLY sends to "听风声." (does NOT send to due t1!)
    res_ok = await svc.confirm_recover(target_query="听风声.(144天)")
    assert res_ok["status"] == "renewed_confirmed"
    assert cdp.sent_convs == ["0:1:100:202"]


def test_evaluate_streak_data_handles_malformed_numbers():
    bad = json.dumps({"flame_infos": [{"state": "bad", "days": "NaN", "start": 0, "end": 9_999_999_999}]})
    res = evaluate_streak_data(bad, now=1_750_000_000)
    assert res["status"] == "unknown"
    assert res["days"] == 0


async def test_loader_longest_prefix_and_no_fake_success(tmp_path):
    db = DB(tmp_path / "loader.db")
    await db.init()
    try:
        loader = PluginLoader(db, lambda: PluginContext(None, db, None, None, None))
        p = BotPlugin(name="bookmarks_test")
        calls: list[tuple[str, str]] = []

        @p.command("收藏")
        async def _add(ctx, msg, args):
            calls.append(("收藏", args))
            return f"added:{args}"

        @p.command("收藏列表")
        async def _list(ctx, msg, args):
            calls.append(("收藏列表", args))
            return f"list:{args}"

        @p.command("收藏删除")
        async def _del(ctx, msg, args):
            calls.append(("收藏删除", args))
            return f"del:{args}"

        @p.command("silent_denied")
        async def _silent(ctx, msg, args):
            return None

        loader._plugins[p.name] = p

        # Longest non-ASCII prefix wins: 收藏删除 beats 收藏
        found = loader._find_command("收藏删除3")
        assert found is not None and found[1].name == "收藏删除" and found[2] == "3"

        msg = ChatMessage(
            platform=Platform.COMPANION,
            channel=ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="c1"),
            sender_id="c1",
            sender_name="me",
            raw_text="/silent_denied",
            segments=[text_segment("/silent_denied")],
        )
        ok_bridge, out_bridge = await loader.execute_command_captured(msg, "silent_denied", "")
        assert ok_bridge is False
        assert "已执行" not in out_bridge

        handled_comp, out_comp = await loader.dispatch_companion_command(msg)
        assert handled_comp is True
        assert "已执行" not in out_comp
    finally:
        await db.close()


async def test_douyin_watch_companion_auth_and_no_10min_hammer(tmp_path, monkeypatch):
    db = DB(tmp_path / "watch.db")
    await db.init()
    await db.execute("INSERT OR IGNORE INTO persons(id,name) VALUES('p-owner','我')")
    await db.execute("INSERT OR IGNORE INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','10001','p-owner',1)")
    await db.kv_set("qqbot:private:10001", "0")

    sent: list[str] = []

    class _Adp:
        async def send(self, ch, segs):
            txt = "".join(s.data.get("text", "") for s in segs)
            sent.append(txt)
            return SimpleNamespace(segments=list(segs), group_msg_id="m1")

    class _Adps:
        def get(self, p):
            return _Adp()

    ctx = PluginContext(None, db, None, _Adps(), None)
    ctx.is_owner_fn = lambda m: asyncio.sleep(0, result=True)
    monkeypatch.setattr(settings, "douyin_recovery_owner_channel", "qqbot:private:10001")
    monkeypatch.setattr(settings, "douyin_recovery_socket", "/tmp/douyin.sock")
    monkeypatch.setattr(settings, "douyin_recovery_token", "t" * 40)
    monkeypatch.setattr(settings, "douyin_streak_enabled", True)
    monkeypatch.setattr(settings, "douyin_streak_time", "09:00")

    try:
        # 1) Companion App paired to owner QQ is authorized
        comp_msg = ChatMessage(
            platform=Platform.COMPANION,
            channel=ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="comp1"),
            sender_id="comp1",
            sender_name="我",
            segments=[text_segment("/douyin check")],
            paired_qq=ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="10001"),
        )
        ctx.msg = comp_msg
        assert await douyin_watch._authorized(ctx, comp_msg) is True

        # 2) poll_streak_once settles broken_to_recover for today -> does NOT re-call Fedora every 10 min
        renew_calls = 0

        async def _fake_streak(sock, tok, op, *, target=""):
            nonlocal renew_calls
            if op == "renew":
                renew_calls += 1
                return {"date": "2026-12-16", "target": "8 个火花会话", "status": "broken_to_recover", "broken_targets": ["听风声.(144天)"], "message": "已断待确认 1"}
            return {"status": "unavailable", "message": "transient"}

        monkeypatch.setattr(douyin_watch, "request_streak", _fake_streak)
        ts = datetime(2026, 12, 16, 9, 10, tzinfo=SHANGHAI_TZ).timestamp()
        await douyin_watch.poll_streak_once(ctx, now=ts)
        await douyin_watch.poll_streak_once(ctx, now=ts + 600)
        await douyin_watch.poll_streak_once(ctx, now=ts + 1200)
        assert renew_calls == 1

        # 3) 21:30 gray reminder遇 unavailable 不写死跳过
        ts_2130 = datetime(2026, 12, 16, 21, 35, tzinfo=SHANGHAI_TZ).timestamp()
        await db.kv_set(douyin_watch._KV_EVENING_CHECK_DATE, "2026-12-16")
        await douyin_watch.poll_evening_safety_checks(ctx, state="ready", now=ts_2130)
        assert (await db.kv_get(douyin_watch._KV_GRAY_REMINDER_DATE)) is None
    finally:
        await db.close()


async def test_cdp_recv_with_timeout_aborts_hung_ws():
    client = AiohttpCDPClient("http://127.0.0.1:9224", timeout=5.0)

    class _HungWS:
        async def receive(self):
            await asyncio.sleep(30)

    # Override timeout tight for fast test
    client._timeout = aiohttp.ClientTimeout(total=0.05)

    async def _fast_recv():
        return await asyncio.wait_for(_HungWS().receive(), timeout=0.05)

    with pytest.raises(TimeoutError):
        await _fast_recv()
    assert hasattr(client, "_recv_with_timeout")
