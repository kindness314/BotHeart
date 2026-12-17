"""Phase 1 集成与契约测试：三层扩展模型、Web/Android 共用声明式卡片、revision 并发同步、独立健康隔离。"""
from __future__ import annotations

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from botheart.config import settings
from botheart.core.db import DB
from botheart.core.extensions import (
    CompanionCardSpec,
    ExtensionManifest,
    ExtensionSettingsSpec,
    SurfaceSpec,
    extensions,
)
from botheart.core.sync_bus import sync_bus
from botheart.identity.companion import CompanionDevices
from botheart.main import create_app


@pytest.fixture
async def p1_app(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "admin_token", "phase1-test-admin-token")
    monkeypatch.setattr(settings, "sandbox_enabled", False)
    monkeypatch.setattr(settings, "napcat_enabled", False)
    monkeypatch.setattr(settings, "qqbot_enabled", False)
    monkeypatch.setattr(settings, "llm_mock", True)
    monkeypatch.setattr(settings, "owner_binding", "qq:owner-p1")

    db = DB(tmp_path / "botheart.db")
    await db.init()
    await db.close()

    sync_bus.reset()
    app = create_app()
    async with app.router.lifespan_context(app):
        yield app


@pytest.mark.asyncio
async def test_declarative_only_extension_works_on_both_web_and_android_with_revision_sync(p1_app):
    """零前端代码（只注册 CompanionCardSpec）的新扩展，应同时在 Web 功能中心与 Android 可用，并支持 409 版本并发保护与跨端失效通知。"""
    ext_id = "mini_probe"
    state = {"count": 1, "mode": "fast"}

    async def _get_card(_db, _device, _channel):
        return {
            "reachable": True,
            "summary_lines": [f"当前计数：{state['count']}", f"模式：{state['mode']}"],
            "metrics": [{"label": "计数", "value": str(state["count"]), "tone": "ok"}],
            "action_rows": [[{"id": "inc", "label": "+1", "style": "primary", "enabled": True}]],
        }

    async def _run_action(_db, _device, _channel, action_id: str, payload: dict):
        if action_id == "inc":
            state["count"] += int(payload.get("step", 1))
            return {"ok": True, "message": f"count={state['count']}"}
        return {"ok": False, "message": "unknown"}

    extensions.register_companion_card(
        CompanionCardSpec(
            id=ext_id,
            title="极简声明式探针",
            subtitle="零 HTML/JS 双端共用",
            get_card_fn=_get_card,
            run_action_fn=_run_action,
            owner_only=True,
            order=5,
        )
    )
    extensions.register_settings(
        ExtensionSettingsSpec(
            ext_id=ext_id,
            schema={"type": "object", "properties": {"mode": {"type": "string"}}},
            get_fn=lambda _deps: asyncio.sleep(0, result={"mode": state["mode"]}),
            save_fn=lambda _deps, vals: asyncio.sleep(0, result=state.update(mode=str(vals.get("mode", "fast"))) or {"mode": state["mode"]}),
        )
    )
    sub_q = sync_bus.subscribe()
    try:
        owner_hdr = {"Authorization": "Bearer phase1-test-admin-token"}
        db = p1_app.state.ctx.db
        async with AsyncClient(transport=ASGITransport(app=p1_app), base_url="http://test") as client:
            # 1. Web 目录立即可见，且 preferred_surface 为 declarative
            cat = await client.get("/api/extensions/catalog", headers=owner_hdr)
            assert cat.status_code == 200
            found = [e for e in cat.json()["extensions"] if e["id"] == ext_id]
            assert len(found) == 1
            assert found[0]["preferred_surface"] == "declarative"
            assert found[0]["has_declarative_card"] is True
            assert found[0]["has_custom_panel"] is False
            assert found[0]["has_settings"] is True

            # 2. Web 读取声明式卡片 + revision
            card1 = await client.get(f"/api/extensions/{ext_id}/card", headers=owner_hdr)
            assert card1.status_code == 200
            rev0 = card1.json()["_meta"]["revision"]
            assert card1.json()["metrics"][0]["value"] == "1"

            # 3. 携带正确 expected_revision 执行动作成功，并广播 resource.changed
            act1 = await client.post(
                f"/api/extensions/{ext_id}/actions/inc",
                headers=owner_hdr,
                json={"step": 2, "expected_revision": rev0},
            )
            assert act1.status_code == 200
            assert act1.json()["ok"] is True
            rev1 = act1.json()["revision"]
            assert rev1 == rev0 + 1

            ev1 = sub_q.get_nowait()
            assert ev1.type == "resource.changed"
            assert ev1.resource == f"extension:{ext_id}:state"
            assert ev1.revision == rev1

            # 4. 携带过期 expected_revision -> 必须返回 409 Conflict（绝不覆盖）
            conflict = await client.post(
                f"/api/extensions/{ext_id}/actions/inc",
                headers=owner_hdr,
                json={"step": 10, "expected_revision": rev0},
            )
            assert conflict.status_code == 409
            assert conflict.json()["detail"]["current_revision"] == rev1
            assert state["count"] == 3  # 未被重复修改

            # 5. Android Companion 端触发动作 -> 同样自动广播失效通知给 Web
            code = await CompanionDevices(db).issue("qq", "owner-p1")
            pair = await client.post("/companion/v1/pair", json={"code": code})
            mob_hdr = {"Authorization": "Bearer " + pair.json()["token"]}
            mob_cards = await client.get("/companion/v1/extensions/cards", headers=mob_hdr)
            assert any(c["id"] == ext_id for c in mob_cards.json()["cards"])

            mob_act = await client.post(
                f"/companion/v1/extensions/{ext_id}/actions/inc",
                headers=mob_hdr,
                json={"step": 1},
            )
            assert mob_act.status_code == 200 and mob_act.json()["ok"] is True
            ev2 = sub_q.get_nowait()
            assert ev2.resource == f"extension:{ext_id}:state"
            assert ev2.actor == "companion"
            assert ev2.revision == rev1 + 1

            # 6. Settings 读写与 409 冲突检测
            s_get = await client.get(f"/api/extensions/{ext_id}/settings", headers=owner_hdr)
            assert s_get.status_code == 200
            s_rev = s_get.json()["_meta"]["revision"]
            s_save = await client.post(
                f"/api/extensions/{ext_id}/settings",
                headers=owner_hdr,
                json={"expected_revision": s_rev, "values": {"mode": "safe"}},
            )
            assert s_save.status_code == 200 and s_save.json()["values"]["mode"] == "safe"
            s_conflict = await client.post(
                f"/api/extensions/{ext_id}/settings",
                headers=owner_hdr,
                json={"expected_revision": s_rev, "values": {"mode": "oops"}},
            )
            assert s_conflict.status_code == 409
    finally:
        sync_bus.unsubscribe(sub_q)
        extensions.unregister(ext_id)


@pytest.mark.asyncio
async def test_runtime_health_isolates_slow_and_failing_extensions_and_serves_es_modules(p1_app):
    """慢扩展超时或异常必须被隔离在 runtime 层，绝不阻塞目录和其他健康扩展。"""
    fast_id = "fast_ext"
    boom_id = "boom_ext"
    slow_id = "slow_ext"

    for eid, title in ((fast_id, "快扩展"), (boom_id, "异常扩展"), (slow_id, "慢扩展")):
        extensions.register_manifest(
            ExtensionManifest(
                id=eid,
                title=title,
                category="tools",
                surfaces=(SurfaceSpec(kind="declarative"),),
            )
        )

    async def _fast_hc(_deps):
        return {"status": "healthy", "message": "ok"}

    async def _boom_hc(_deps):
        raise RuntimeError("boom")

    async def _slow_hc(_deps):
        await asyncio.sleep(5.0)
        return {"status": "healthy"}

    extensions.register_health_check(fast_id, _fast_hc)
    extensions.register_health_check(boom_id, _boom_hc)
    extensions.register_health_check(slow_id, _slow_hc)
    try:
        # 1. check_all_runtimes(timeout_s=0.3) 应在 ~0.3s 内返回并隔离 slow/boom
        rts = await extensions.check_all_runtimes(p1_app.state.ctx, timeout_s=0.3)
        by_id = {r.extension_id: r for r in rts}
        assert by_id[fast_id].status == "healthy"
        assert by_id[boom_id].status == "error"
        assert by_id[slow_id].status == "unavailable"

        # 2. 静态 ES Modules（/static/* 301 重定向至版本化路径）与 /api/ops/doctor 可正常访问
        owner_hdr = {"Authorization": "Bearer phase1-test-admin-token"}
        async with AsyncClient(transport=ASGITransport(app=p1_app), base_url="http://test") as client:
            for mod in (
                "/static/core/sync.js",
                "/static/features/declarative-card.js",
                "/static/features/feature-center.js",
            ):
                redir = await client.get(mod, follow_redirects=False)
                assert redir.status_code == 301, mod
                loc = redir.headers.get("location", "")
                assert loc.startswith("/static/releases/"), loc
                resp = await client.get(loc)
                assert resp.status_code == 200, loc
                assert "javascript" in resp.headers.get("content-type", "")

            assert (await client.get("/api/ops/doctor")).status_code == 401
            doc = await client.get("/api/ops/doctor", headers=owner_hdr)
            assert doc.status_code == 200
            assert doc.json()["overall"] in ("PASS", "WARN", "FAIL")
    finally:
        for eid in (fast_id, boom_id, slow_id):
            extensions.unregister(eid)
