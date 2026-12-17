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
