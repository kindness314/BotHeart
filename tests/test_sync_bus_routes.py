"""A3 多端状态同步测试：覆盖写路由 resource.changed 发布、actor 传递与失败写不误广播负控。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from botheart.config import settings
from botheart.core.db import DB
from botheart.core.sync_bus import sync_bus
from botheart.web.api import WebDeps, _sync_resource_for_write, create_api_router


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("POST", "/api/reading/plan", "reading:queue"),
        ("POST", "/api/reading/candidates/c1/adopt", "reading:queue"),
        ("POST", "/api/reading/reflections/r1/decide", "reading:reflections"),
        ("POST", "/api/reading/self-summaries", "reading:reflections"),
        ("PUT", "/api/persona", "persona:profile"),
        ("POST", "/api/growth/g1/correct", "persona:profile"),
        ("POST", "/api/persona/revisions", "persona:revisions"),
        ("POST", "/api/persona/revisions/rev1/decide", "persona:revisions"),
        ("PUT", "/api/settings", "settings:core"),
        ("PUT", "/api/llm_profiles/default", "settings:llm_profiles"),
        ("DELETE", "/api/memories/m1", "memory:items"),
        ("POST", "/api/message-trash/restore", "memory:trash"),
        ("POST", "/api/tasks", "tasks:list"),
        ("PATCH", "/api/tasks/t1", "tasks:list"),
        ("PUT", "/api/guardrails/cost", "guardrails:rules"),
        ("POST", "/api/persons", "persons:list"),
        # 非写或只读预览不触发
        ("GET", "/api/tasks", None),
        ("POST", "/api/guardrails/prices/preview", None),
    ],
)
def test_sync_resource_mapping_table(method: str, path: str, expected: str | None):
    assert _sync_resource_for_write(method, path) == expected


@pytest.mark.asyncio
async def test_write_routes_bump_sync_bus_and_failed_writes_do_not(tmp_path, monkeypatch):
    sync_bus.reset()
    monkeypatch.setattr(settings, "admin_token", "sync-test-admin-token")
    monkeypatch.setattr(settings, "data_dir", tmp_path)

    db = DB(tmp_path / "sync.db")
    await db.init()

    app = FastAPI()
    deps = WebDeps(
        db=db,
        llm=SimpleNamespace(mock=True),
        settings=settings,
    )
    app.include_router(create_api_router(deps))

    hdr = {"Authorization": "Bearer sync-test-admin-token", "X-BH-Client-Id": "web:tab-alpha"}
    q = sync_bus.subscribe()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. 创建任务 -> tasks:list 递增且带 actor
            r0 = sync_bus.get_revision("tasks:list")
            resp = await client.post("/api/tasks", headers=hdr, json={"title": "验证同步任务", "priority": "normal"})
            assert resp.status_code == 200
            assert sync_bus.get_revision("tasks:list") == r0 + 1
            ev = q.get_nowait()
            assert ev.resource == "tasks:list"
            assert ev.actor == "web:tab-alpha"

            # 2. 创建人物 -> persons:list 递增
            p0 = sync_bus.get_revision("persons:list")
            resp = await client.post("/api/persons", headers=hdr, json={"name": "同步测试人物"})
            assert resp.status_code == 200
            assert sync_bus.get_revision("persons:list") == p0 + 1
            ev2 = q.get_nowait()
            assert ev2.resource == "persons:list"

            # 3. 负控：校验失败（422/400）的写操作绝不触发 bump
            t_before = sync_bus.get_revision("tasks:list")
            bad = await client.post("/api/tasks", headers=hdr, json={"title": ""})
            assert bad.status_code >= 400
            assert sync_bus.get_revision("tasks:list") == t_before
            assert q.empty()

            # 4. 负控：未鉴权写操作绝不触发 bump
            unauth = await client.post("/api/persons", json={"name": "越权"})
            assert unauth.status_code == 401
            assert sync_bus.get_revision("persons:list") == p0 + 1
            assert q.empty()
    finally:
        sync_bus.unsubscribe(q)
        await db.close()


@pytest.mark.asyncio
async def test_ext_panel_nonce_csp_and_ext_api_non2xx_no_bump(tmp_path):
    """验证沙箱扩展面板使用一次性 nonce CSP，以及扩展 API 非 2xx 不触发 sync_bus.bump 且 dict 返回带 no-store。"""
    import asyncio
    import re
    import httpx
    from fastapi import APIRouter, FastAPI
    from fastapi.responses import JSONResponse
    from botheart.core.extensions import ExtensionRegistry, PanelSpec
    from botheart.core.sync_bus import SyncBus
    from botheart.web.extensions_routes import register_extension_routes

    reg = ExtensionRegistry()
    bus = SyncBus()
    reg.register_panel(PanelSpec(id="demo", title="Demo", subtitle="", html="<div id='x'></div>", script_asset="p.js"))
    reg.register_api("demo", "GET", "info", lambda req, deps: asyncio.sleep(0, result={"ok": True}))
    reg.register_api("demo", "POST", "fail", lambda req, deps: asyncio.sleep(0, result=JSONResponse({"ok": False}, status_code=409)))

    app = FastAPI()
    router = APIRouter()
    api = APIRouter(prefix="/api")

    async def allow_owner():
        return True

    deps = SimpleNamespace(settings=SimpleNamespace(admin_token="ext-test-token"))
    register_extension_routes(router, api, deps, allow_owner, registry=reg, bus=bus)
    app.include_router(router)
    app.include_router(api)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        tk = await client.post("/api/extensions/demo/panel-ticket")
        assert tk.status_code == 200
        frame = await client.get(tk.json()["url"])
        assert frame.status_code == 200
        csp = frame.headers.get("content-security-policy", "")
        assert "sandbox allow-scripts" in csp
        assert "script-src 'self'" not in csp
        m = re.search(r"script-src 'nonce-([^']+)'", csp)
        assert m, f"missing nonce in CSP: {csp}"
        nonce = m.group(1)
        assert frame.text.count(f'nonce="{nonce}"') == 2

        hdr = {"Authorization": "Bearer ext-test-token"}
        info = await client.get("/api/ext/demo/info", headers=hdr)
        assert info.status_code == 200
        assert "no-store" in (info.headers.get("cache-control") or "")

        rev0 = bus.get_revision("extension:demo:state")
        fail_res = await client.post("/api/ext/demo/fail", headers=hdr)
        assert fail_res.status_code == 409
        assert bus.get_revision("extension:demo:state") == rev0

