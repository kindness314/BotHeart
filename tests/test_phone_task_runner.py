"""Tests for Phone Agent Phase 2 (phone_task_runner) and Phase 3 (DeepLink & sanitized recipe memory)."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from botheart.core.db import DB
from botheart.core.phone_actions import PhoneActionBroker, validate_phone_action
from botheart.core.phone_recipes import (
    PhoneRecipeStore,
    match_deeplink_for_goal,
    resolve_deeplink,
    sanitize_skeleton_steps,
)
from botheart.core.phone_task_runner import PhoneTaskManager, phone_task_manager
from botheart.identity.companion import CompanionDevices
from botheart.schemas.message import ChannelType, ChatChannel, Platform
from botheart.web.companion import companion_router


def test_deeplink_whitelist_and_sanitized_recipes():
    dl = resolve_deeplink("meituan_search", "霸王茶姬")
    assert dl["package"] == "com.sankuai.meituan"
    assert "imeituan://" in dl["uri"]

    with pytest.raises(ValueError):
        resolve_deeplink("alipay_pay", "100")

    matched = match_deeplink_for_goal("在美团搜霸王茶姬并加购", installed_packages={"com.sankuai.meituan"})
    assert matched is not None and matched["entry_id"] == "meituan_search" and matched["query"] == "霸王茶姬"

    # Not installed -> skip DeepLink
    assert match_deeplink_for_goal("在美团搜霸王茶姬", installed_packages={"com.tencent.mm"}) is None

    # Validate action allowlist
    norm, confirm, _ = validate_phone_action("open_deeplink", {"entry_id": "bilibili_search", "query": "周杰伦"})
    assert norm["package"] == "tv.danmaku.bili" and confirm is False

    # Sanitization strips all user input & sensitive hints
    sanitized = sanitize_skeleton_steps([
        {"op": "input_and_submit", "pkg": "com.sankuai.meituan", "target_hint": "我的住址13800138000"},
        {"op": "click_index", "pkg": "com.sankuai.meituan", "target_hint": "手机号13800138000"},
        {"op": "click_index", "pkg": "com.sankuai.meituan", "target_hint": "加入购物车"},
    ])
    assert sanitized[0]["target_hint"] == "<user_input>"
    assert sanitized[1]["target_hint"] == "<redacted>"
    assert sanitized[2]["target_hint"] == "加入购物车"


@pytest.mark.asyncio
async def test_recipe_store_auto_invalidates_after_two_failures(tmp_path):
    db = DB(tmp_path / "recipes.db")
    await db.init()
    try:
        store = PhoneRecipeStore()
        rec = await store.save_recipe(
            "美团搜索奶茶加购",
            "com.sankuai.meituan",
            [{"op": "open_deeplink", "target_hint": "meituan_search"}, {"op": "click_index", "target_hint": "加购"}],
            db=db,
        )
        assert store.find_matching("帮我在美团搜索奶茶加购") is not None

        # Persists cleanly across fresh instance
        store2 = PhoneRecipeStore()
        await store2.load(db)
        assert store2.find_matching("美团搜索奶茶加购") is not None

        # Two consecutive failures auto-evict the recipe
        await store2.record_outcome(rec.recipe_id, False, db=db)
        assert store2.find_matching("美团搜索奶茶加购") is not None
        await store2.record_outcome(rec.recipe_id, False, db=db)
        assert store2.find_matching("美团搜索奶茶加购") is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_phone_task_runner_deeplink_act_and_done():
    broker = PhoneActionBroker()
    mgr = PhoneTaskManager(broker=broker)
    ch, dev = "companion:private:d1", "dev1"
    broker.register_capabilities(
        ch, dev, supports_phone_actions=True, ui_protocol=2,
        installed_apps=[{"package": "com.sankuai.meituan", "label": "美团"}],
    )

    events: list[dict] = []

    async def sink(ev: dict) -> None:
        events.append(ev)
        if ev.get("type") == "device_action":
            act = ev["action"]
            rid = act["request_id"]
            name = act["action"]
            if name == "open_deeplink":
                broker.complete_action(rid, channel_key=ch, device_id=dev, ok=True, message="已直达美团")
            elif name == "ui_inspect":
                broker.complete_action(
                    rid, channel_key=ch, device_id=dev, ok=True, message="ok",
                    details={
                        "snapshot_id": 1001, "package": "com.sankuai.meituan",
                        "state_hash": f"hash-{len(events)}", "count": 6,
                        "nodes_json": '[{"i":1,"text":"加入购物车","b":[700,800,950,860],"flags":"c"}]',
                    },
                )
            elif name == "ui_act":
                broker.complete_action(
                    rid, channel_key=ch, device_id=dev, ok=True, message="已点击加入购物车",
                    details={"code": "ok", "pkg_after": "com.sankuai.meituan", "state_hash_after": "hash-after", "changed": True},
                )

    step_calls = 0

    async def decide(obs: dict) -> dict:
        nonlocal step_calls
        step_calls += 1
        if step_calls == 1:
            return {"decision": "act", "op": "click_index", "snapshot_id": obs["snapshot_id"], "index": 1, "reason": "点加购"}
        return {"decision": "done", "summary": "已加入购物车"}

    with broker.bind_stream_sink(ch, dev, sink):
        res = await mgr.run_task(ch, dev, "在美团搜霸王茶姬加购", budget=6, decide_fn=decide)

    assert res["ok"] is True
    assert res["state"] == "done"
    assert any(s["op"] == "open_deeplink" for s in res["skeleton"])
    assert any(e.get("type") == "task_state" and e.get("state") == "done" for e in events)


@pytest.mark.asyncio
async def test_phone_task_runner_reflection_and_takeover_resume():
    broker = PhoneActionBroker()
    mgr = PhoneTaskManager(broker=broker)
    ch, dev = "companion:private:d2", "dev2"
    broker.register_capabilities(ch, dev, supports_phone_actions=True, ui_protocol=2)

    inspect_seq = 0
    seen_reflections: list[str] = []
    takeover_seen = asyncio.Event()
    active_task_id = ""

    async def sink(ev: dict) -> None:
        nonlocal inspect_seq, active_task_id
        if ev.get("type") == "task_state":
            active_task_id = ev.get("task_id", active_task_id)
            if ev.get("state") == "takeover":
                takeover_seen.set()
        if ev.get("type") == "device_action":
            act = ev["action"]
            rid = act["request_id"]
            if act["action"] == "ui_inspect":
                inspect_seq += 1
                # First 3 frames return identical state_hash to trigger reflection
                h = "same-hash" if inspect_seq <= 3 else f"changed-{inspect_seq}"
                broker.complete_action(
                    rid, channel_key=ch, device_id=dev, ok=True, message="ok",
                    details={"snapshot_id": 2000 + inspect_seq, "package": "com.example.app", "state_hash": h, "count": 8, "nodes_json": "[]"},
                )
            elif act["action"] == "ui_act":
                broker.complete_action(
                    rid, channel_key=ch, device_id=dev, ok=True, message="ok",
                    details={"code": "ok", "changed": False},
                )

    async def decide(obs: dict) -> dict:
        if obs.get("reflection"):
            seen_reflections.append(obs["reflection"])
            return {"decision": "takeover", "reason": "请完成滑动验证"}
        if obs["step"] >= 4:
            return {"decision": "done", "summary": "验证后已完成"}
        return {"decision": "act", "op": "scroll_down", "reason": "尝试滚动"}

    async def resume_worker():
        await asyncio.wait_for(takeover_seen.wait(), timeout=3.0)
        # Wrong device rejected
        ok_bad, _ = mgr.resume_task(active_task_id, channel_key=ch, device_id="other-dev")
        assert ok_bad is False
        # Right device resumes
        ok_good, _ = mgr.resume_task(active_task_id, channel_key=ch, device_id=dev)
        assert ok_good is True

    with broker.bind_stream_sink(ch, dev, sink):
        t_resume = asyncio.create_task(resume_worker())
        res = await mgr.run_task(ch, dev, "测试反思与接管", budget=8, decide_fn=decide)
        await t_resume

    assert len(seen_reflections) >= 1
    assert res["ok"] is True
    assert res["state"] == "done"


@pytest.mark.asyncio
async def test_phone_task_runner_sensitive_package_and_companion_routes(tmp_path):
    db = DB(tmp_path / "task_routes.db")
    await db.init()
    try:
        await db.execute("INSERT INTO persons(id,name) VALUES('p-owner','主人')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qq','10001','p-owner',1)")
        devices = CompanionDevices(db)
        code = await devices.issue("qq", "10001")
        token = await devices.redeem(code, label="Xiaomi16")
        dev = await devices.authenticate(token)
        ch_key = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id=dev["channel_id"]).key()

        from botheart.core.phone_actions import phone_actions as global_broker
        global_broker.register_capabilities(ch_key, dev["id"], supports_phone_actions=True, ui_protocol=2)

        takeover_evt = asyncio.Event()
        tid_holder = {"id": ""}

        async def sink(ev: dict) -> None:
            if ev.get("type") == "task_state":
                tid_holder["id"] = ev.get("task_id", "")
                if ev.get("state") == "takeover":
                    takeover_evt.set()
            if ev.get("type") == "device_action":
                act = ev["action"]
                global_broker.complete_action(
                    act["request_id"], channel_key=ch_key, device_id=dev["id"],
                    ok=False, message="安全拦截",
                    details={"package": "com.eg.android.AlipayGphone", "blocked_reason": "sensitive_package"},
                )

        class DummyOrch:
            async def handle_companion(self, *a, **kw):
                return "ok"

        app = FastAPI()
        app.include_router(companion_router(db, DummyOrch()))

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with global_broker.bind_stream_sink(ch_key, dev["id"], sink):
                task = asyncio.create_task(
                    phone_task_manager.run_task(ch_key, dev["id"], "查看支付宝账单", budget=4)
                )
                await asyncio.wait_for(takeover_evt.wait(), timeout=3.0)
                r_abort = await client.post(
                    f"/companion/v1/phone-task/{tid_holder['id']}/abort",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert r_abort.status_code == 200
                res = await task
                assert res["ok"] is False
                assert res["state"] == "aborted"
    finally:
        global_broker.revoke_device_by_id(dev["id"])
        await db.close()
