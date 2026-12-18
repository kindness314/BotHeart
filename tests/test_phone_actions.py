"""Tests for Phase 2 controlled phone actions protocol, broker, and Companion API routes."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from botheart.core.db import DB
from botheart.core.phone_actions import (
    PHONE_TOOL_NAMES,
    PHONE_TOOL_SCHEMAS,
    PhoneActionBroker,
    phone_actions,
    validate_phone_action,
)
from botheart.identity.companion import CompanionDevices
from botheart.schemas.message import ChannelType, ChatChannel, Platform
from botheart.web.companion import companion_router


def test_validate_phone_actions_allowlist_and_bounds():
    params, confirm, summary = validate_phone_action(
        "set_alarm", {"hour": 7, "minute": 30, "message": "起床", "days": [1, 2, 1]}
    )
    assert params == {"hour": 7, "minute": 30, "message": "起床", "days": [1, 2], "skip_ui": True}
    assert confirm is False
    assert "07:30" in summary

    params, confirm, _ = validate_phone_action("communicate", {"kind": "sms", "target": "13800138000", "body": "马上到"})
    assert confirm is True
    assert params == {"kind": "sms", "target": "13800138000", "body": "马上到"}

    # Phase 3 notifications & RemoteInput reply
    params, confirm, _ = validate_phone_action("read_notifications", {"app_name": "微信", "limit": 5})
    assert confirm is False
    assert params == {"app_name": "微信", "limit": 5}

    params, confirm, summary = validate_phone_action(
        "reply_notification",
        {"notification_key": "0|com.tencent.mm|1|null|100", "reply_text": "马上到", "recipient_label": "张三"},
    )
    assert confirm is True
    assert "张三" in summary

    # Phase 4 Accessibility UI inspect & act safety gate
    params, confirm, _ = validate_phone_action("ui_inspect", {"max_nodes": 30})
    assert confirm is False
    assert params == {"max_nodes": 30}

    _, confirm_low, _ = validate_phone_action("ui_act", {"op": "click_text", "target": "设置"})
    assert confirm_low is False

    _, confirm_pay, _ = validate_phone_action("ui_act", {"op": "click_text", "target": "立即支付"})
    assert confirm_pay is True

    _, confirm_del, _ = validate_phone_action("ui_act", {"op": "click_text", "target": "删除聊天记录"})
    assert confirm_del is True

    _, confirm_send, _ = validate_phone_action("ui_act", {"op": "click_text", "target": "发送"})
    assert confirm_send is True

    # P1 media, status, contact lookup, and combined scenes
    params, confirm, _ = validate_phone_action("media_control", {"op": "next"})
    assert confirm is False and params == {"op": "next"}

    params, confirm, _ = validate_phone_action("device_status", {})
    assert confirm is False and params == {}

    params, confirm, _ = validate_phone_action("find_contact", {"query": "妈妈"})
    assert confirm is False and params == {"query": "妈妈"}

    params, confirm, _ = validate_phone_action("run_scene", {"scene": "sleep", "alarm_hour": 7, "alarm_minute": 30})
    assert confirm is False and params == {"scene": "sleep", "alarm_hour": 7, "alarm_minute": 30}

    with pytest.raises(ValueError):
        validate_phone_action("set_alarm", {"hour": 25, "minute": 0})
    with pytest.raises(ValueError):
        validate_phone_action("set_timer", {"seconds": 0})
    with pytest.raises(ValueError):
        validate_phone_action("open_app", {"app_name": "", "package_name": "../bad"})
    with pytest.raises(ValueError):
        validate_phone_action("control", {"target": "reboot", "action": "on"})
    with pytest.raises(ValueError):
        validate_phone_action("shell_exec", {"cmd": "id"})


@pytest.mark.asyncio
async def test_broker_dispatch_stream_sink_and_security_isolation():
    broker = PhoneActionBroker()
    ch = "companion:private:dev1"
    dev = "device-a"

    res = await broker.dispatch_and_wait(ch, dev, "set_timer", {"seconds": 60}, timeout=0.2)
    assert res["ok"] is False

    reg = broker.register_capabilities(
        ch, dev, supports_phone_actions=True, assistant_active=True,
        installed_apps=[{"package": "com.tencent.mm", "label": "微信"}],
    )
    assert reg["apps_count"] == 1
    assert broker.has_phone_actions(ch, dev) is True

    pushed: list[dict] = []

    async def sink(event: dict) -> None:
        pushed.append(event)

    async def runner():
        with broker.bind_stream_sink(ch, dev, sink):
            return await broker.dispatch_and_wait(
                ch, dev, "open_app", {"app_name": "微信"}, timeout=2.0,
            )

    task = asyncio.create_task(runner())
    await asyncio.sleep(0.05)

    assert len(pushed) == 1
    action = pushed[0]["action"]
    assert action["action"] == "open_app"
    assert action["params"]["package_name"] == "com.tencent.mm"
    rid = action["request_id"]

    # Wrong device cannot complete this action
    ok_wrong, _ = broker.complete_action(rid, channel_key=ch, device_id="device-b", ok=True, message="spoof")
    assert ok_wrong is False

    # Correct device completes it
    ok_right, _ = broker.complete_action(rid, channel_key=ch, device_id=dev, ok=True, message="已打开微信")
    assert ok_right is True

    # Replay rejected
    ok_replay, _ = broker.complete_action(rid, channel_key=ch, device_id=dev, ok=True, message="again")
    assert ok_replay is False

    result = await task
    assert result["ok"] is True
    assert result["message"] == "已打开微信"


@pytest.mark.asyncio
async def test_broker_revoke_cancels_inflight_action():
    broker = PhoneActionBroker()
    ch = "companion:private:dev2"
    dev = "device-revoke"
    broker.register_capabilities(ch, dev, supports_phone_actions=True)

    task = asyncio.create_task(
        broker.dispatch_and_wait(ch, dev, "show_alarms", {}, timeout=5.0)
    )
    await asyncio.sleep(0.05)
    broker.revoke_device(ch, dev)
    res = await task
    assert res["ok"] is False
    assert "撤销" in res["message"]
    assert broker.has_phone_actions(ch, dev) is False


@pytest.mark.asyncio
async def test_companion_phone_action_routes_owner_only_and_stream_roundtrip(tmp_path):
    db = DB(tmp_path / "phone_actions.db")
    await db.init()
    owner_device = None
    try:
        await db.execute("INSERT INTO persons(id,name) VALUES('p-owner','主人'),('p-guest','路人')")
        await db.execute(
            "INSERT INTO bindings(platform,external_id,person_id,is_owner) "
            "VALUES('qq','10001','p-owner',1),('qq','20002','p-guest',0)"
        )
        devices = CompanionDevices(db)
        owner_code = await devices.issue("qq", "10001")
        owner_token = await devices.redeem(owner_code, label="Xiaomi16")
        owner_device = await devices.authenticate(owner_token)

        # Create a second paired device whose owner flag is later stripped to verify owner-only gate
        await db.execute("UPDATE bindings SET is_owner=1 WHERE external_id='20002'")
        guest_code = await devices.issue("qq", "20002")
        guest_token = await devices.redeem(guest_code, label="DemotedPhone")
        await db.execute("UPDATE bindings SET is_owner=0 WHERE external_id='20002'")

        captured_screen: list[str] = []

        class FakeOrchestrator:
            async def handle_companion(
                self, channel, person_id, text, *, receipt=None, attachments=None,
                paired_qq=None, device_id="", on_chunk=None, screen_context="",
            ):
                captured_screen.append(screen_context)
                if "闹钟" in text:
                    outcome = await phone_actions.dispatch_and_wait(
                        channel.key(), device_id, "set_alarm",
                        {"hour": 8, "minute": 0, "message": "开会"},
                        timeout=3.0,
                    )
                    reply = f"好啦，{outcome['message']}"
                    if on_chunk:
                        await on_chunk("replace", reply)
                    return reply
                return "收到"

        app = FastAPI()
        app.include_router(companion_router(db, FakeOrchestrator()))

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Non-owner rejected (401 at device auth or 403 at owner gate)
            r_guest = await client.post(
                "/companion/v1/device-capabilities",
                headers={"Authorization": f"Bearer {guest_token}"},
                json={"supports_phone_actions": True, "assistant_active": True},
            )
            assert r_guest.status_code in (401, 403)

            # Owner can register capabilities
            r_owner = await client.post(
                "/companion/v1/device-capabilities",
                headers={"Authorization": f"Bearer {owner_token}"},
                json={
                    "supports_phone_actions": True,
                    "assistant_active": True,
                    "installed_apps": [{"package": "com.autonavi.minimap", "label": "高德地图"}],
                },
            )
            assert r_owner.status_code == 200
            assert r_owner.json()["apps_count"] == 1

            # GET /messages advertises supports_phone_actions
            r_msg = await client.get(
                "/companion/v1/messages",
                headers={"Authorization": f"Bearer {owner_token}"},
            )
            assert r_msg.status_code == 200
            assert r_msg.json()["supports_phone_actions"] is True

            # Streaming roundtrip: concurrently acknowledge via /device-actions/{rid}/result
            # (ASGITransport collects ASGI stream chunks before yielding to caller, so a concurrent
            # task simulates the Android client receiving/polling and posting the execution receipt.)
            async def device_ack_worker():
                for _ in range(40):
                    r_pending = await client.get(
                        "/companion/v1/device-actions/pending",
                        headers={"Authorization": f"Bearer {owner_token}"},
                    )
                    assert r_pending.status_code == 200
                    pending = r_pending.json()["actions"]
                    if pending:
                        rid = pending[0]["request_id"]
                        r_res = await client.post(
                            f"/companion/v1/device-actions/{rid}/result",
                            headers={"Authorization": f"Bearer {owner_token}"},
                            json={"ok": True, "message": "已设置 08:00 闹钟「开会」"},
                        )
                        assert r_res.status_code == 200
                        return rid
                    await asyncio.sleep(0.05)
                raise AssertionError("pending device action never appeared")

            ack_task = asyncio.create_task(device_ack_worker())
            events: list[dict] = []
            async with client.stream(
                "POST",
                "/companion/v1/chat/stream",
                headers={"Authorization": f"Bearer {owner_token}"},
                json={
                    "text": "帮我定明天8点的闹钟",
                    "screen_context": "微信 - 当前在群聊",
                    "supports_phone_actions": True,
                },
            ) as resp:
                assert resp.status_code == 200
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    events.append(json.loads(line))

            acked_rid = await ack_task
            action_events = [e for e in events if e.get("type") == "device_action"]
            assert len(action_events) == 1
            assert action_events[0]["action"]["request_id"] == acked_rid
            done = [e for e in events if e.get("type") == "done"][-1]
            assert "08:00" in done["reply"]
            assert captured_screen == ["微信 - 当前在群聊"]
    finally:
        if owner_device is not None:
            phone_actions.revoke_device(
                ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE,
                            channel_id=owner_device["channel_id"]).key(),
                owner_device["id"],
            )
        await db.close()


def test_phone_tool_schemas_well_formed():
    names = {item["function"]["name"] for item in PHONE_TOOL_SCHEMAS}
    assert names == PHONE_TOOL_NAMES


def test_tts_text_cleaning():
    from botheart.core.tts import clean_tts_text

    assert clean_tts_text("你好 **世界** https://example.com/a\x00") == "你好 世界 链接"
    assert clean_tts_text("   ") == ""


@pytest.mark.asyncio
async def test_orchestrator_ref_forwards_screen_context_and_allow_phone_actions():
    from types import SimpleNamespace
    from botheart.main import _OrchestratorRef

    seen: dict = {}

    class _InnerOrch:
        async def handle_companion(self, channel, person_id, text, **kwargs):
            seen.update(kwargs)
            return "ok"

    ref = _OrchestratorRef(SimpleNamespace(orchestrator=_InnerOrch()))
    ch = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="c1")
    out = await ref.handle_companion(
        ch, "p1", "hi", device_id="d1", screen_context="微信页面", allow_phone_actions=True,
    )
    assert out == "ok"
    assert seen["screen_context"] == "微信页面"
    assert seen["allow_phone_actions"] is True


def test_bind_stream_sink_no_zombie_restore():
    broker = PhoneActionBroker()

    async def sink_a(_e): ...
    async def sink_b(_e): ...

    ctx_a = broker.bind_stream_sink("ch", "dev", sink_a)
    ctx_b = broker.bind_stream_sink("ch", "dev", sink_b)
    ctx_a.__enter__()
    ctx_b.__enter__()
    # 流 A 先退出，流 B 后退出，绝不能把已结束的 sink_a 恢复回 _sinks
    ctx_a.__exit__(None, None, None)
    ctx_b.__exit__(None, None, None)
    assert ("ch", "dev") not in broker._sinks


@pytest.mark.asyncio
async def test_admin_revoke_companion_device_clears_broker(tmp_path):
    from types import SimpleNamespace
    import httpx
    from fastapi import FastAPI
    from botheart.identity.companion import CompanionDevices
    from botheart.web.api import WebDeps, create_api_router

    db = DB(str(tmp_path / "revoke.db"))
    await db.init()
    try:
        await db.execute("INSERT INTO persons(id,name) VALUES('p-owner','主人')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qq','10001','p-owner',1)")
        devices = CompanionDevices(db)
        code = await devices.issue("qq", "10001")
        token = await devices.redeem(code, label="Xiaomi")
        dev = await devices.authenticate(token)
        dev_id = dev["id"]
        ch_key = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id=dev["channel_id"]).key()
        phone_actions.register_capabilities(ch_key, dev_id, supports_phone_actions=True)
        assert phone_actions.has_phone_actions(ch_key, dev_id) is True

        app = FastAPI()
        app.include_router(create_api_router(WebDeps(db=db, llm=None, settings=SimpleNamespace(admin_token="test-admin-secret"))))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.delete(
                f"/api/companion/devices/{dev_id}",
                headers={"Authorization": "Bearer test-admin-secret"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json() == {"ok": True}
        assert phone_actions.has_phone_actions(ch_key, dev_id) is False
    finally:
        await db.close()


def test_control_target_action_combination_and_json_clip():
    from botheart.core.phone_actions import _clip_detail_string, validate_phone_action

    with pytest.raises(ValueError, match="不支持动作"):
        validate_phone_action("control", {"target": "dnd", "action": "up"})
    with pytest.raises(ValueError, match="不支持动作"):
        validate_phone_action("control", {"target": "wifi_settings", "action": "off"})

    big = json.dumps([{"id": i, "text": "x" * 100} for i in range(40)], ensure_ascii=False)
    clipped = _clip_detail_string("notifications_json", big, 450)
    parsed = json.loads(clipped)
    assert isinstance(parsed, list) and len(parsed) >= 1 and len(clipped) <= 450


@pytest.mark.asyncio
async def test_capabilities_ui_protocol_metrics_and_tts_stream(tmp_path, monkeypatch):
    import botheart.core.tts as tts_mod

    db = DB(tmp_path / "voice_v2.db")
    await db.init()
    try:
        await db.execute("INSERT INTO persons(id,name) VALUES('p-owner','主人')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qq','10001','p-owner',1)")
        devices = CompanionDevices(db)
        code = await devices.issue("qq", "10001")
        token = await devices.redeem(code, label="Xiaomi16")
        dev = await devices.authenticate(token)
        ch_key = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id=dev["channel_id"]).key()

        async def fake_stream(text: str, *, device_id: str = ""):
            yield b"ID3-chunk-1-", "audio/mpeg"
            yield b"chunk-2", "audio/mpeg"

        monkeypatch.setattr(tts_mod, "synthesize_speech_stream", fake_stream)

        class DummyOrch:
            async def handle_companion(self, *a, **kw):
                return "ok"

        app = FastAPI()
        app.include_router(companion_router(db, DummyOrch()))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r_cap = await client.post(
                "/companion/v1/device-capabilities",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "supports_phone_actions": True,
                    "assistant_active": True,
                    "ui_protocol": 2,
                    "voice_metrics": {"wake_confirmed": 5, "wake_rejected": 2, "tts_first_audio_avg_ms": 820},
                },
            )
            assert r_cap.status_code == 200, r_cap.text
            assert r_cap.json()["ui_protocol"] == 2
            assert phone_actions.get_ui_protocol(ch_key, dev["id"]) == 2
            assert phone_actions.get_voice_metrics(ch_key, dev["id"])["wake_rejected"] == 2

            r_stream = await client.post(
                "/companion/v1/tts/stream",
                headers={"Authorization": f"Bearer {token}"},
                json={"text": "你好呀"},
            )
            assert r_stream.status_code == 200
            assert r_stream.headers["content-type"].startswith("audio/mpeg")
            assert r_stream.content == b"ID3-chunk-1-chunk-2"
    finally:
        phone_actions.revoke_device_by_id(dev["id"])
        await db.close()


def test_phone_agent_phase1_v2_primitives_and_protocol_negotiation():
    from botheart.core.phone_actions import get_phone_tool_schemas

    p_idx, confirm_idx, _ = validate_phone_action("ui_act", {"op": "click_index", "snapshot_id": 123456, "index": 3})
    assert p_idx == {"op": "click_index", "snapshot_id": 123456, "index": 3}
    assert confirm_idx is False

    p_tap, _, _ = validate_phone_action("ui_act", {"op": "tap_xy", "x": 500, "y": 820})
    assert p_tap == {"op": "tap_xy", "x": 500, "y": 820}

    p_swipe, _, _ = validate_phone_action("ui_act", {"op": "swipe", "x1": 500, "y1": 800, "x2": 500, "y2": 200, "duration_ms": 400})
    assert p_swipe["duration_ms"] == 400

    p_in, confirm_in, _ = validate_phone_action("ui_act", {"op": "input_and_submit", "snapshot_id": 99, "index": 2, "text": "霸王茶姬"})
    assert p_in["text"] == "霸王茶姬" and confirm_in is False

    p_wait, _, _ = validate_phone_action("ui_act", {"op": "wait_ms", "ms": 800})
    assert p_wait == {"op": "wait_ms", "ms": 800}

    p_rec, _, _ = validate_phone_action("ui_act", {"op": "recents"})
    assert p_rec == {"op": "recents"}

    # Bounds rejection
    with pytest.raises(ValueError):
        validate_phone_action("ui_act", {"op": "tap_xy", "x": 1001, "y": 100})
    with pytest.raises(ValueError):
        validate_phone_action("ui_act", {"op": "click_index", "snapshot_id": 0, "index": 1})
    with pytest.raises(ValueError):
        validate_phone_action("ui_act", {"op": "wait_ms", "ms": 9999})

    # Protocol negotiation: v1 hides v2 ops, v2 exposes them
    s_v1 = {t["function"]["name"]: t["function"] for t in get_phone_tool_schemas(1)}
    s_v2 = {t["function"]["name"]: t["function"] for t in get_phone_tool_schemas(2)}
    assert "click_index" not in s_v1["phone_ui_act"]["parameters"]["properties"]["op"]["enum"]
    assert "click_index" in s_v2["phone_ui_act"]["parameters"]["properties"]["op"]["enum"]
    assert "include_vision" not in s_v1["phone_ui_inspect"]["parameters"]["properties"]
    assert "include_vision" in s_v2["phone_ui_inspect"]["parameters"]["properties"]




