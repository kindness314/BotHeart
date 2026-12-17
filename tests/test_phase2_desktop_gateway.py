"""Phase 2 安全网关与 Server-First 验收测试。

覆盖 6.3 审计全部 Phase 2 P0/P1 门槛：
- Hub 首页 no-store + 版本化 /static/releases/<id>/... immutable 路径 + /api/panel/meta 身份握手
- Desktop Gateway 一次性 boot 票据消费、HttpOnly SameSite=Strict 会话隔离、Host/Origin 校验
- 管理员令牌仅在本地安全网关向 /api/* 注入，绝不进入 /static/* 或 /ext-console/* 或 localStorage
- 中心离线时自动呈现内置 Recovery UI 与 /__desktop/probe 恢复探测
- Phase 0 doctor 检查 DESKTOP_BRIDGE_TOKEN_BASELINE 由 WARN 转为 PASS
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import aiohttp
from aiohttp import web
import pytest
from httpx import ASGITransport, AsyncClient

from botheart.config import settings
from botheart.core.db import DB
from botheart.main import create_app
from botheart.ops.doctor import run_doctor


def _load_mod(rel_path: str, name: str):
    path = Path(__file__).resolve().parent.parent / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.asyncio
async def test_hub_serves_versioned_static_release_and_panel_meta(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "admin_token", "p2-hub-admin-token")
    monkeypatch.setattr(settings, "sandbox_enabled", False)
    monkeypatch.setattr(settings, "napcat_enabled", False)
    monkeypatch.setattr(settings, "qqbot_enabled", False)
    monkeypatch.setattr(settings, "llm_mock", True)

    db = DB(tmp_path / "botheart.db")
    await db.init()
    await db.close()

    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            meta = await client.get("/api/panel/meta")
            assert meta.status_code == 200
            assert meta.headers.get("cache-control") == "no-store"
            meta_json = meta.json()
            assert meta_json["product"] == "BotHeart"
            rel_id = meta_json["panel_release"]
            assert rel_id.startswith("r-")

            idx = await client.get("/")
            assert idx.status_code == 200
            assert idx.headers.get("cache-control") == "no-store"
            assert f"/static/releases/{rel_id}/core/host.js" in idx.text
            assert f"/static/releases/{rel_id}/features/feature-center.js" in idx.text

            asset = await client.get(f"/static/releases/{rel_id}/core/host.js")
            assert asset.status_code == 200
            assert "immutable" in asset.headers.get("cache-control", "")
            assert "BHHost" in asset.text

            # 严防路径穿越
            traversal = await client.get(f"/static/releases/{rel_id}/../../config.py")
            assert traversal.status_code == 404


@pytest.mark.asyncio
async def test_desktop_gateway_server_first_session_isolation_and_recovery():
    """验证 Server-First 本地安全网关的会话隔离、令牌注入边界、扩展控制台隔离与离线恢复。"""
    proxy_mod = _load_mod("desktop/panel_proxy.py", "panel_proxy_p2_test")
    seen_requests: list[dict] = []

    async def handle_index(req: web.Request) -> web.Response:
        seen_requests.append({"path": req.path, "auth": req.headers.get("Authorization"), "cookie": req.headers.get("Cookie")})
        return web.Response(text="<html><body>REMOTE_HUB_V2</body></html>", content_type="text/html", headers={"Cache-Control": "no-store"})

    async def handle_static(req: web.Request) -> web.Response:
        seen_requests.append({"path": req.path, "auth": req.headers.get("Authorization"), "cookie": req.headers.get("Cookie")})
        return web.Response(text="console.log('remote_asset');", content_type="application/javascript")

    async def handle_api(req: web.Request) -> web.Response:
        seen_requests.append({"path": req.path, "auth": req.headers.get("Authorization"), "cookie": req.headers.get("Cookie")})
        if req.path == "/api/panel/meta":
            return web.json_response({"product": "BotHeart", "panel_release": "r-test123", "bridge_min_version": 1})
        if req.headers.get("Authorization") != "Bearer SECRET_ADMIN_TOKEN":
            return web.json_response({"detail": "unauth"}, status=401)
        return web.json_response({"ok": True})

    async def handle_ext_console(req: web.Request) -> web.Response:
        seen_requests.append({
            "path": req.path,
            "auth": req.headers.get("Authorization"),
            "cookie": req.headers.get("Cookie"),
            "origin": req.headers.get("Origin"),
        })
        return web.json_response({"console_auth_header": req.headers.get("Authorization")})

    async def handle_ext_panel(req: web.Request) -> web.Response:
        seen_requests.append({"path": req.path, "auth": req.headers.get("Authorization"), "cookie": req.headers.get("Cookie")})
        return web.Response(text="<html><body>SANDBOX_PANEL</body></html>", content_type="text/html")

    upstream_app = web.Application()
    upstream_app.router.add_get("/", handle_index)
    upstream_app.router.add_get("/static/{tail:.*}", handle_static)
    upstream_app.router.add_get("/api/{tail:.*}", handle_api)
    upstream_app.router.add_get("/ext-console/{tail:.*}", handle_ext_console)
    upstream_app.router.add_get("/ext-panel/{tail:.*}", handle_ext_panel)

    runner = web.AppRunner(upstream_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    up_port = site._server.sockets[0].getsockname()[1]

    proxy = proxy_mod.PanelProxy(
        static_dir=None,  # Server-First 无需本地静态目录
        api_url=f"http://127.0.0.1:{up_port}",
        port=0,
        server_first=True,
        upstream_token="SECRET_ADMIN_TOKEN",
        require_desktop_session=True,
    )
    proxy.start()
    try:
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as client:
            # 1. 未通过 boot 拿会话前，直接调 /api 与 /ext-console 一律 401
            async with client.get(f"{proxy.url}/api/status") as r:
                assert r.status == 401
            async with client.get(f"{proxy.url}/ext-console/demo/") as r:
                assert r.status == 401

            # 2. 一次性 boot 票据成功签发 HttpOnly 会话并跳转首页；重放同一票据返回 403
            boot_url = proxy.boot_url
            async with client.get(boot_url, allow_redirects=False) as r:
                assert r.status == 302
                assert r.headers.get("Location") == "/"
                assert "HttpOnly" in (r.headers.get("Set-Cookie") or "")
            async with client.get(boot_url, allow_redirects=False) as r_replay:
                assert r_replay.status == 403

            # 3. Server-First 首页与 /static/* 实时拉自中心，且绝不注入管理员 Authorization
            async with client.get(f"{proxy.url}/") as r:
                assert r.status == 200
                assert "REMOTE_HUB_V2" in await r.text()
            async with client.get(f"{proxy.url}/static/app.js") as r:
                assert r.status == 200
                assert "remote_asset" in await r.text()

            # 4. 已认证桌面会话访问 /api/status：网关自动注入 Authorization 且剥离本地 bh_desktop_session Cookie
            async with client.get(f"{proxy.url}/api/status") as r:
                assert r.status == 200
                assert (await r.json())["ok"] is True

            # 5. 跨源 Origin 或伪造 Host 必须 403
            async with client.get(f"{proxy.url}/api/status", headers={"Origin": "https://evil.example"}) as r:
                assert r.status == 403
            async with client.get(f"{proxy.url}/api/status", headers={"Host": "evil.example:8765"}) as r:
                assert r.status == 403

            # 6. /ext-console/* 与 /ext-panel/* 绝不注入全局管理员 Authorization（认证隔离）
            async with client.get(f"{proxy.url}/ext-console/demo/", headers={"Origin": proxy.url}) as r:
                assert r.status == 200
                assert (await r.json())["console_auth_header"] is None
            async with aiohttp.ClientSession() as no_cookie_client:
                async with no_cookie_client.get(f"{proxy.url}/ext-panel/demo/?t=sig", headers={"Origin": "null"}) as r:
                    assert r.status == 200
                    assert "SANDBOX_PANEL" in await r.text()
                async with no_cookie_client.get(f"{proxy.url}/ext-panel/demo/?t=sig", headers={"Origin": "https://evil.example"}) as r:
                    assert r.status == 403

            # 7. 核验上游实际收到的请求头边界
            by_path = {x["path"]: x for x in seen_requests}
            assert by_path["/"]["auth"] is None
            assert by_path["/static/app.js"]["auth"] is None
            assert by_path["/api/status"]["auth"] == "Bearer SECRET_ADMIN_TOKEN"
            assert "bh_desktop_session" not in (by_path["/api/status"]["cookie"] or "")
            assert by_path["/ext-console/demo/"]["auth"] is None
            assert by_path["/ext-console/demo/"]["origin"] == f"http://127.0.0.1:{up_port}"
            assert by_path["/ext-panel/demo/"]["auth"] is None

            # 8. 探针在中心在线时返回 ok=True；中心停机后 `/` 自动呈现 Recovery UI 且 probe 返回 ok=False
            async with client.post(f"{proxy.url}/__desktop/probe") as r:
                assert r.status == 200 and (await r.json())["ok"] is True

            await runner.cleanup()
            runner = None

            async with client.get(f"{proxy.url}/") as r:
                assert r.status == 503
                body = await r.text()
                assert "RECOVERY" in body and "重新检测并连接" in body
            async with client.post(f"{proxy.url}/__desktop/probe") as r:
                assert r.status == 502 and (await r.json())["ok"] is False
    finally:
        proxy.stop()
        if runner is not None:
            await runner.cleanup()


def test_desktop_bridge_contract_and_doctor_passes_token_baseline():
    desktop_mod = _load_mod("desktop/desktop_app.py", "desktop_app_p2_test")
    bridge = desktop_mod._DesktopBridge()
    info = bridge.get_desktop_info()
    assert info["bridge_version"] == 1
    assert "external_url.open" in info["capabilities"]
    assert not hasattr(desktop_mod, "inject_token")

    # Phase 0 doctor 安全基线检查应正式从 WARN 变为 PASS
    repo_root = Path(__file__).resolve().parent.parent
    report = run_doctor(repo_root=repo_root)
    sec = [c for c in report.checks if c.code == "DESKTOP_BRIDGE_TOKEN_BASELINE"][0]
    assert sec.level == "PASS", sec.summary
