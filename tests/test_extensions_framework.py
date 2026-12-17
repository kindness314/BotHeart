"""Tests for BotHeart generic external extension framework (zero business coupling)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from botheart.config import settings
from botheart.core.db import DB
from botheart.core.extensions import (
    CompanionCardSpec,
    ConsoleSpec,
    ExtensionRegistry,
    PanelSpec,
    extensions as global_extensions,
)
from botheart.identity.companion import CompanionDevices
from botheart.plugins.loader import PluginLoader
from botheart.web.api import WebDeps, create_api_router
from botheart.web.companion import companion_router


@pytest.mark.asyncio
async def test_extension_web_console_and_companion_slots(tmp_path, monkeypatch):
    admin_token = "botheart-ext-admin-secret-123456"
    db = DB(tmp_path / "ext_fw.db")
    await db.init()
    asset_dir = tmp_path / "demo_assets"
    asset_dir.mkdir()
    (asset_dir / "panel.js").write_text("console.log('demo');", encoding="utf-8")

    actions_called: list[tuple[str, dict]] = []
    global_extensions.clear()
    try:
        monkeypatch.setattr(settings, "admin_token", admin_token)

        async def _demo_status(_req, _deps):
            return {"ok": True, "hello": "world"}

        async def _demo_webhook(_req, _deps):
            return {"ok": True, "public": True}

        async def _open_session(_req, _deps):
            return {"ok": True, "url": "/ext-console/demo/", "external": False}

        async def _proxy_http(_req, subpath, _deps):
            return PlainTextResponse(f"console:{subpath}")

        async def _get_card(_db, _device, _channel):
            return {
                "reachable": True,
                "active_running": False,
                "summary_lines": ["状态：空闲"],
                "chip_groups": [],
                "action_rows": [
                    [{"id": "ping", "label": "测试动作", "style": "primary", "enabled": True}]
                ],
            }

        async def _run_action(_db, _device, _channel, action_id, payload):
            actions_called.append((action_id, dict(payload)))
            return {"ok": True, "message": f"done:{action_id}"}

        global_extensions.register_api("demo", "GET", "status", _demo_status, auth="owner")
        global_extensions.register_api("demo", "POST", "webhook", _demo_webhook, auth="public")
        global_extensions.register_panel(
            PanelSpec(id="demo", title="示例扩展", subtitle="通用面板", html="<div id='demoBox'></div>", script_asset="panel.js")
        )
        global_extensions.register_asset_dir("demo", asset_dir)
        global_extensions.register_console(
            ConsoleSpec(id="demo", title="示例控制台", open_session_fn=_open_session, proxy_http_fn=_proxy_http)
        )
        global_extensions.register_companion_card(
            CompanionCardSpec(
                id="demo",
                title="示例扩展",
                subtitle="通用卡片",
                get_card_fn=_get_card,
                run_action_fn=_run_action,
                owner_only=True,
            )
        )

        # Seed owner + non-owner paired devices
        await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_owner", "Owner"))
        await db.execute("INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)", ("p_owner", "qqbot", "owner1"))
        await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_guest", "Guest"))
        await db.execute("INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)", ("p_guest", "qqbot", "guest1"))
        devices = CompanionDevices(db)
        owner_tok = await devices.redeem(await devices.issue("qqbot", "owner1"), label="OwnerPhone")
        guest_tok = await devices.redeem(await devices.issue("qqbot", "guest1"), label="GuestPhone")
        # 模拟 guest 设备随后被撤销拥有者权限
        await db.execute("UPDATE bindings SET is_owner=0 WHERE platform='qqbot' AND external_id='guest1'")

        app = FastAPI()
        deps = WebDeps(db=db, llm=SimpleNamespace(mock=True), settings=settings)
        app.include_router(create_api_router(deps))
        app.include_router(companion_router(db, SimpleNamespace()))

        def _checks():
            with TestClient(app) as tc:
                hdr = {"Authorization": f"Bearer {admin_token}"}
                # Owner API requires admin token
                assert tc.get("/api/ext/demo/status").status_code == 401
                assert tc.get("/api/ext/demo/status", headers=hdr).json() == {"ok": True, "hello": "world"}
                # Public webhook route accessible without admin token
                assert tc.post("/api/ext/demo/webhook").json() == {"ok": True, "public": True}

                # Panels & assets (+ path traversal rejected) + sandboxed iframe panel ticket
                rp = tc.get("/api/extensions/panels", headers=hdr)
                assert rp.status_code == 200
                assert rp.json()["panels"][0]["id"] == "demo"
                ra = tc.get("/api/extensions/demo/asset/panel.js", headers=hdr)
                assert ra.status_code == 200
                assert "demo" in ra.text
                assert tc.get("/api/extensions/demo/asset/..secret", headers=hdr).status_code == 404

                # Catalog 不下发原始 html/script_url，仅声明 frame=True；/ext-panel 强制票据与 sandbox CSP
                cat = tc.get("/api/extensions/catalog", headers=hdr)
                assert cat.status_code == 200
                demo_entry = [e for e in cat.json()["extensions"] if e["id"] == "demo"][0]
                assert demo_entry["custom_panel"] == {"frame": True}

                assert tc.post("/api/extensions/demo/panel-ticket").status_code == 401
                assert tc.get("/ext-panel/demo/").status_code == 401
                assert tc.get("/ext-panel/demo/?t=1.forged").status_code == 401
                tk_resp = tc.post("/api/extensions/demo/panel-ticket", headers=hdr)
                assert tk_resp.status_code == 200
                tk_data = tk_resp.json()
                assert tk_data["url"].startswith("/ext-panel/demo/?t=")
                frame_resp = tc.get(tk_data["url"])
                assert frame_resp.status_code == 200
                frame_csp = frame_resp.headers.get("content-security-policy", "")
                assert "sandbox allow-scripts" in frame_csp
                assert "connect-src 'none'" in frame_csp
                assert "/ext-panel/demo/bridge.js?t=" in frame_resp.text
                assert tc.get(f"/ext-panel/demo/bridge.js?t={tk_data['ticket']}").status_code == 200
                assert tc.get(f"/ext-panel/demo/asset/panel.js?t={tk_data['ticket']}").status_code == 200
                # 跨扩展复用票据必须被拒（404 或 401）
                assert tc.get(f"/ext-panel/other/?t={tk_data['ticket']}").status_code in (401, 404)

                # Console session + cookie auth
                assert tc.get("/ext-console/demo/").status_code == 401
                rs = tc.post("/api/extensions/demo/console-session", headers=hdr)
                assert rs.status_code == 200
                assert "bh_ext_console" in rs.cookies
                rc = tc.get("/ext-console/demo/hello")
                assert rc.status_code == 200
                assert rc.text == "console:hello"

                # Companion cards: revoked/non-owner device gets 401; owner succeeds
                g_hdr = {"Authorization": f"Bearer {guest_tok}"}
                o_hdr = {"Authorization": f"Bearer {owner_tok}"}
                assert tc.get("/companion/v1/extensions/cards", headers=g_hdr).status_code == 401
                assert tc.get("/companion/v1/extensions/demo/card", headers=g_hdr).status_code == 401
                assert tc.post("/companion/v1/extensions/demo/actions/ping", headers=g_hdr, json={}).status_code == 401

                card_ids = [c["id"] for c in tc.get("/companion/v1/extensions/cards", headers=o_hdr).json()["cards"]]
                assert "demo" in card_ids
                card_r = tc.get("/companion/v1/extensions/demo/card", headers=o_hdr)
                assert card_r.status_code == 200
                assert card_r.json()["reachable"] is True
                act_r = tc.post("/companion/v1/extensions/demo/actions/ping", headers=o_hdr, json={"k": 1})
                assert act_r.status_code == 200
                assert act_r.json() == {"ok": True, "message": "done:ping"}

        await asyncio.to_thread(_checks)
        assert actions_called == [("ping", {"k": 1})]
    finally:
        global_extensions.clear()
        await db.close()


@pytest.mark.asyncio
async def test_extra_plugins_dir_discovery_and_lifecycle(tmp_path, monkeypatch):
    db = DB(tmp_path / "ext_loader.db")
    await db.init()
    extra_dir = tmp_path / "ext_root"
    pkg_dir = extra_dir / "sample_ext"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "plugin.py").write_text(
        "from botheart.plugins.base import BotPlugin\n"
        "from botheart.core.extensions import PanelSpec\n"
        "plugin = BotPlugin('sample_ext', '测试外部扩展')\n"
        "def register_extensions(reg):\n"
        "    reg.register_panel(PanelSpec(id='sample', title='样本', html='<div>ok</div>'))\n"
        "def unregister_extensions(reg):\n"
        "    reg.unregister('sample')\n",
        encoding="utf-8",
    )
    global_extensions.clear()
    try:
        monkeypatch.setattr(settings, "extra_plugins_dir", str(extra_dir))
        monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
        loader = PluginLoader(db, lambda: SimpleNamespace(db=db, bus=None))
        await loader.load_all()
        assert "sample_ext" in loader._plugins
        assert any(p.id == "sample" for p in global_extensions.list_panels())
        await loader.set_enabled("sample_ext", False)
        assert not any(p.id == "sample" for p in global_extensions.list_panels())
    finally:
        global_extensions.clear()
        await db.close()
