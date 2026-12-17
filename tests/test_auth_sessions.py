"""C1 管理员 HttpOnly 会话认证、CSRF 校验、单会话注销与全会话吊销测试。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from botheart.config import settings
from botheart.core.db import DB
from botheart.web.api import WebDeps, create_api_router
from botheart.web.body_limits import PANEL_SESSION_COOKIE, reset_panel_session_revocations


@pytest.mark.asyncio
async def test_auth_session_cookie_lifecycle_and_csrf_guard(tmp_path, monkeypatch):
    reset_panel_session_revocations()
    admin_tok = "session-secret-token-2026"
    monkeypatch.setattr(settings, "admin_token", admin_tok)
    monkeypatch.setattr(settings, "data_dir", tmp_path)

    db = DB(tmp_path / "auth.db")
    await db.init()

    app = FastAPI()
    deps = WebDeps(
        db=db,
        llm=SimpleNamespace(mock=True, base_url="http://mock", usage_snapshot=lambda: {}),
        settings=settings,
    )
    app.include_router(create_api_router(deps))

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. 错误令牌登录被拒
            bad = await client.post("/api/auth/session", json={"token": "wrong"})
            assert bad.status_code == 401
            assert PANEL_SESSION_COOKIE not in bad.cookies

            # 2. 正确令牌登录 -> 下发 HttpOnly + SameSite=Strict Cookie
            ok = await client.post("/api/auth/session", json={"token": admin_tok})
            assert ok.status_code == 200
            set_cookie = ok.headers.get("set-cookie", "").lower()
            assert "httponly" in set_cookie
            assert "samesite=strict" in set_cookie
            assert PANEL_SESSION_COOKIE in ok.cookies

            # 3. 仅凭 Cookie（无 Bearer）访问 GET 接口成功
            st = await client.get("/api/status")
            assert st.status_code == 200

            # 4. 负控：Cookie 写请求携带跨源 Origin 或无同源头 -> 401 拒绝（防 CSRF）
            csrf_cross = await client.post(
                "/api/tasks",
                headers={"Origin": "https://evil.example"},
                json={"title": "csrf", "priority": "normal"},
            )
            assert csrf_cross.status_code == 401

            csrf_missing = await client.post(
                "/api/tasks",
                json={"title": "csrf-no-origin", "priority": "normal"},
            )
            assert csrf_missing.status_code == 401

            # 5. 同源 Origin 的 Cookie 写请求放行
            same_origin = await client.post(
                "/api/tasks",
                headers={"Origin": "http://test"},
                json={"title": "legit-cookie-task", "priority": "normal"},
            )
            assert same_origin.status_code == 200

            # 6. 单会话注销后该 Cookie 立即失效
            saved_cookie = client.cookies.get(PANEL_SESSION_COOKIE)
            out = await client.delete("/api/auth/session", headers={"Origin": "http://test"})
            assert out.status_code == 200
            # 重放已注销的旧 Cookie 必须被拒
            replay = await client.get("/api/status", cookies={PANEL_SESSION_COOKIE: saved_cookie})
            assert replay.status_code == 401

            # 7. 全会话吊销（DELETE /api/auth/sessions）使已签发的所有会话全部失效
            ok2 = await client.post("/api/auth/session", json={"token": admin_tok})
            assert ok2.status_code == 200
            c2 = ok2.cookies.get(PANEL_SESSION_COOKIE)
            assert (await client.get("/api/status", cookies={PANEL_SESSION_COOKIE: c2})).status_code == 200

            rev_all = await client.delete("/api/auth/sessions", headers={"Authorization": f"Bearer {admin_tok}"})
            assert rev_all.status_code == 200
            assert (await client.get("/api/status", cookies={PANEL_SESSION_COOKIE: c2})).status_code == 401

            # 7b. 同秒内重新登录（revoke_all 之后立刻 POST /api/auth/session）必须立即可用，不能永久 401
            ok3 = await client.post("/api/auth/session", json={"token": admin_tok})
            assert ok3.status_code == 200
            c3 = ok3.cookies.get(PANEL_SESSION_COOKIE)
            assert (await client.get("/api/status", cookies={PANEL_SESSION_COOKIE: c3})).status_code == 200

            # 7b-2. 同秒内再次全会话吊销，必须使刚签发的 c3 立即 401
            rev_all2 = await client.delete("/api/auth/sessions", headers={"Authorization": f"Bearer {admin_tok}"})
            assert rev_all2.status_code == 200
            assert (await client.get("/api/status", cookies={PANEL_SESSION_COOKIE: c3})).status_code == 401

            # 7c. 携带已吊销/过期 Cookie 同源注销必须返回 200 并清除 Cookie（不能误报 403）
            stale_logout = await client.delete(
                "/api/auth/session",
                headers={"Origin": "http://test"},
                cookies={PANEL_SESSION_COOKIE: c2},
            )
            assert stale_logout.status_code == 200
            assert f"{PANEL_SESSION_COOKIE}=" in (stale_logout.headers.get("set-cookie") or "")

            # 8. Bearer 模式（桌面网关 / 脚本）仍完全不受影响
            assert (await client.get("/api/status", headers={"Authorization": f"Bearer {admin_tok}"})).status_code == 200
    finally:
        reset_panel_session_revocations()
        await db.close()
