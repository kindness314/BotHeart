"""Round 2 联合审计 Batch 5B（交付与构建恢复：P0-3 / P1-1 / P1-3）真实行为回归测试。"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from aiohttp import web

from botheart.douyin_recovery import _STREAK_STATES, streak_view
from botheart.douyin_recovery_relay import (
    _PRECHECK_HEAL_OK_STATES,
    _PRECHECK_HEALTH_OK_STATES,
    _precheck_exit_code,
    _run_local_precheck,
)

ROOT = Path(__file__).resolve().parent.parent


def test_douyin_precheck_ok_states_are_strict_subset_of_real_streak_states():
    """P1-1：抖音预检接受的成功状态集合必须是 streak_view 白名单 _STREAK_STATES 的非空子集。"""
    assert _PRECHECK_HEAL_OK_STATES
    assert _PRECHECK_HEALTH_OK_STATES
    assert _PRECHECK_HEAL_OK_STATES <= _STREAK_STATES
    assert _PRECHECK_HEALTH_OK_STATES <= _STREAK_STATES
    for st in _PRECHECK_HEAL_OK_STATES:
        assert streak_view({"status": st})["status"] == st
        assert _precheck_exit_code("heal_reload", st) == 0
    for st in _PRECHECK_HEALTH_OK_STATES:
        assert streak_view({"status": st})["status"] == st
        assert _precheck_exit_code("health", st) == 0
    for bad in ("unavailable", "login_required", "account_mismatch", "target_mismatch", "unknown", ""):
        assert _precheck_exit_code("heal_reload", bad) == 1
        assert _precheck_exit_code("health", bad) == 1


@pytest.mark.asyncio
async def test_douyin_precheck_end_to_end_http_exit_codes(monkeypatch):
    """P1-1：端到端命中本地中继 /douyin/streak，经 streak_view 清洗后返回真实进程退出码。"""
    current_state = {"status": "already_renewed", "message": "ok"}

    async def handle_streak(request: web.Request) -> web.Response:
        return web.json_response(streak_view(current_state))

    app = web.Application()
    app.router.add_post("/douyin/streak", handle_streak)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setenv("BOTHEART_DOUYIN_RECOVERY_TOKEN", "test_precheck_token_0123456789abcdef")
        monkeypatch.setenv("BOTHEART_DOUYIN_RECOVERY_LOOPBACK_PORT", str(port))

        current_state["status"] = "already_renewed"
        assert await _run_local_precheck("heal_reload") == 0
        current_state["status"] = "due"
        assert await _run_local_precheck("heal_reload") == 0
        current_state["status"] = "broken_to_recover"
        assert await _run_local_precheck("health") == 0
        assert await _run_local_precheck("heal_reload") == 1
        current_state["status"] = "login_required"
        assert await _run_local_precheck("health") == 1
        current_state["status"] = "unavailable"
        assert await _run_local_precheck("heal_reload") == 1
    finally:
        await runner.cleanup()


def test_index_html_cache_bust_matches_split_panel_qq():
    """P1-3 + B9 + C2：index.html 退役手写 ?v=，使用 data-release-base 统一版本化并按需懒加载 panel-qq.js。"""
    html = (ROOT / "botheart" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    app_js = (ROOT / "botheart" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    assert "?v=" not in html
    assert 'data-release-base="/static/"' in html
    assert 'src="/static/app.js"' in html
    assert 'src="/static/panel-qq.js"' not in html
    assert 'loadScriptOnce("panel-qq.js")' in app_js
