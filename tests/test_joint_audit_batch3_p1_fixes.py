"""联合审计 Batch 3（跨端 P1：QQBot/Desktop/Android/Web）回归测试。"""
from __future__ import annotations

import base64
import importlib.util
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from botheart.adapters.qqbot.gateway import QQBotGateway, _MAX_LANE_EVENTS
from botheart.core.db import DB
from botheart.identity.companion import CompanionDevices
from botheart.web.companion import MAX_ATTACHMENT_BYTES, MAX_UPLOAD_BODY, companion_router


@pytest.mark.asyncio
async def test_p1_gw_1_qqbot_lane_overflow_preserves_control_events_and_logs(caplog):
    """P1-GW-1: 单会话队列溢出不得挤出控制事件，且首次溢出即记录节流告警。"""
    gw = QQBotGateway(
        token_fn=AsyncMock(return_value="tok"),
        gateway_url_fn=AsyncMock(return_value="wss://127.0.0.1"),
        on_event=AsyncMock(),
    )
    # 预先塞入 1 条控制事件 + 63 条普通消息，且暂挂 worker 防止立刻消费
    key = ("c2c", "user_hot")
    gw._queue_event("C2C_MSG_REJECT", {"openid": "user_hot"})
    lane = gw._event_lanes[key]
    lane.worker.cancel()
    with caplog.at_level(logging.WARNING, logger="botheart.adapters.qqbot.gateway"):
        for i in range(_MAX_LANE_EVENTS + 10):
            gw._queue_event("C2C_MESSAGE_CREATE", {"author": {"user_openid": "user_hot"}, "id": f"m_{i}"})
        gw._queue_event("C2C_MSG_RECEIVE", {"openid": "user_hot"})

    event_types = [et for et, _, _ in lane.events]
    assert "C2C_MSG_REJECT" in event_types
    assert "C2C_MSG_RECEIVE" in event_types
    assert len(lane.events) <= _MAX_LANE_EVENTS
    assert any("单会话队列达到上限" in r.getMessage() for r in caplog.records)


def test_p1_desk_1_and_2_tunnel_owner_and_token_precedence(tmp_path, monkeypatch):
    """P1-DESK-1 & P1-DESK-2: 隧道清理必须复用 Test-BotHeartTunnelOwner；桌面端令牌优先级与 Hub 一致。"""
    repo_root = Path(__file__).resolve().parents[1]
    ps1 = (repo_root / "desktop" / "start-remote.ps1").read_text(encoding="utf-8")
    # Stop-StaleBotHeartTunnel 中不再使用 IndexOf 子串匹配，而是调用 Test-BotHeartTunnelOwner
    stop_fn = ps1.split("function Stop-StaleBotHeartTunnel", 1)[1].split("function Split-Win32CommandLine", 1)[0]
    assert "Test-BotHeartTunnelOwner" in stop_fn
    assert "IndexOf(" not in stop_fn

    # Desktop read_token 优先 .env（与 Hub 一致），其次才读 data/admin_token.txt
    spec = importlib.util.spec_from_file_location("desktop_app_p1", repo_root / "desktop" / "desktop_app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.delenv("BOTHEART_ADMIN_TOKEN", raising=False)
    monkeypatch.setattr(mod, "app_root", lambda: tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "admin_token.txt").write_text("old-auto-token\n", encoding="utf-8")
    assert mod.read_token() == "old-auto-token"

    (tmp_path / ".env").write_text("BOTHEART_ADMIN_TOKEN=new-env-token\n", encoding="utf-8")
    assert mod.read_token() == "new-env-token"

    monkeypatch.setenv("BOTHEART_ADMIN_TOKEN", "proc-env-token")
    assert mod.read_token() == "proc-env-token"


def test_p1_and_1_and_web_1_source_contracts():
    """P1-AND-1 & P1-WEB-1: Android 旧凭据升级在主线程校验连接后落盘；Web QQ 绑定草稿代次。"""
    repo_root = Path(__file__).resolve().parents[1]
    java = (repo_root / "client" / "src" / "org" / "botheart" / "companion" / "ChatSession.java").read_text(encoding="utf-8")
    bg_block = java.split("boolean identify =", 1)[1].split("}, result -> {", 1)[0]
    assert "identified.save(context)" not in bg_block
    ui_block = java.split("if (result.identified() != null) {", 1)[1].split("var page = new ArrayList", 1)[0]
    assert "if (current != connection) return;" in ui_block
    assert "result.identified().save(context);" in ui_block

    js = (repo_root / "botheart" / "web" / "static" / "panel-qq.js").read_text(encoding="utf-8")
    assert "let qqDraftVersion = 0;" in js
    assert "draftVerAtPick !== qqDraftVersion" in js
    assert "draftVer === qqDraftVersion" in js
    assert "qqCurrent === target" in js


@pytest.mark.asyncio
async def test_p1_and_2_companion_accepts_android_slash_escaped_12mib_payload(tmp_path):
    """P1-AND-2: Android JSONObject 将 Base64 '/' 转义为 '\\/' 时，合法 12 MiB 附件不得触发 413。"""
    # 全 0xFF 的 12 MiB 载荷在标准 Base64 中几乎全是 '/'，经 Android JSONObject 转义为 '\/' 体积翻倍
    b64_max = base64.b64encode(b"\xff" * MAX_ATTACHMENT_BYTES).decode("ascii")
    android_escaped = b64_max.replace("/", "\\/")
    raw_json = f'{{"name":"max.bin","mime":"application/octet-stream","data":"{android_escaped}"}}'.encode("utf-8")
    assert len(raw_json) <= MAX_UPLOAD_BODY

    # 实际通过路由上传一个包含大量 '\/' 转义的附件，验证能成功解码并落盘
    db = DB(tmp_path / "att.db")
    await db.init()
    try:
        await db.execute("INSERT INTO persons(id, name, created_at) VALUES('p1', 'Owner', 1)")
        await db.execute("INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES('p1', 'qq', '10086', 1)")
        devices = CompanionDevices(db)
        code = await devices.issue("qq", "10086")
        tok = await devices.redeem(code, label="TestPhone")
        app = FastAPI()
        app.include_router(companion_router(db, None))
        payload_bytes = b"\xff" * 4096
        escaped_b64 = base64.b64encode(payload_bytes).decode("ascii").replace("/", "\\/")
        raw_body = f'{{"name":"slashes.bin","mime":"application/octet-stream","data":"{escaped_b64}"}}'.encode("utf-8")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/companion/v1/attachments",
                content=raw_body,
                headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
            )
            assert resp.status_code == 200
            att_id = resp.json()["id"]
            dl = await client.get(
                f"/companion/v1/attachments/{att_id}",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert dl.status_code == 200
            assert base64.b64decode(dl.json()["data"]) == payload_bytes
    finally:
        await db.close()
