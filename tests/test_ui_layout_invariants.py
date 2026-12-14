"""UI 布局与安全不变量防回归门禁测试。

防止再次出现：
1. 卡片使用伪边距导致扩展内容顶边/错位；
2. display:flex/inline-flex 覆盖 HTML [hidden] 导致隐藏按钮泄漏显示；
3. Hub CSP 阻断功能中心扩展动态脚本（blob:）或放松出 unsafe-inline / unsafe-eval。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from botheart.config import settings
from botheart.core.db import DB
from botheart.main import create_app


def test_style_css_enforces_real_card_padding_and_hidden_rule():
    css = (Path(__file__).resolve().parent.parent / "botheart" / "web" / "static" / "style.css").read_text(encoding="utf-8")
    assert "[hidden] { display: none !important; }" in css
    assert "#fcStage .card" in css
    assert "padding: var(--s4) var(--s5);" in css
    assert "box-sizing: border-box;" in css


@pytest.mark.asyncio
async def test_hub_csp_allows_blob_extension_scripts_without_unsafe_directives(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "admin_token", "ui-invariant-admin-token")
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
            resp = await client.get("/")
            assert resp.status_code == 200
            csp = resp.headers.get("content-security-policy", "")
            assert "script-src 'self' blob:" in csp
            assert "unsafe-eval" not in csp
            assert "object-src 'none'" in csp
