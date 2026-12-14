"""Phase 3 双模分支节点中枢（NodeHub + protocol/v1 + Reverse WS + AgentMeter node://）集成测试。"""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

from aiohttp import web
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from botheart.agentmeter.client import AgentMeterClient
from botheart.config import settings
from botheart.core.db import DB
from botheart.core.nodes import (
    NodeCallError,
    NodeHub,
    match_route,
    node_hub,
    parse_node_uri,
    validate_service_path,
)
from botheart.main import create_app


def test_python_hub_matches_shared_protocol_v1_golden_fixtures():
    """Python 中心必须 100% 通过与 Go 节点共享的 protocol/v1 黄金语料。"""
    fx_path = Path(__file__).resolve().parent.parent / "protocol" / "v1" / "fixtures" / "valid_and_invalid.json"
    fx = json.loads(fx_path.read_text(encoding="utf-8"))

    for p in fx["path_validation"]["valid"]:
        assert validate_service_path(p) == p
    for p in fx["path_validation"]["invalid"]:
        with pytest.raises(NodeCallError) as ei:
            validate_service_path(p)
        assert ei.value.code == "INVALID_PATH"

    for rm in fx["route_matching"]:
        for tc in rm["cases"]:
            assert match_route(rm["pattern"], rm["method"], tc["method"], tc["path"]) is tc["match"]

    assert parse_node_uri("node://win-pc/agentmeter") == ("win-pc", "agentmeter")
    assert parse_node_uri("http://127.0.0.1:7318") is None


@pytest.mark.asyncio
async def test_direct_transport_policy_no_redirect_and_persistence(tmp_path):
    """验证 Direct HTTP 模式、中心白名单裁定、禁跟随 3xx 及 nodes.json 持久化（不含明文 token）。"""
    async def handle_ok(_req):
        return web.json_response({"ok": True, "from": "direct"})

    async def handle_redir(_req):
        raise web.HTTPFound(location="http://169.254.169.254/latest/meta-data")

    app = web.Application()
    app.router.add_get("/api/status", handle_ok)
    app.router.add_get("/api/redir", handle_redir)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    try:
        store = tmp_path / "nodes.json"
        hub = NodeHub(store)
        rec, tok = hub.register_node(
            node_id="fedora-box",
            title="Fedora 节点",
            trust_tier="legacy_http",
            transport_mode="direct",
            direct_url=f"http://127.0.0.1:{port}",
            allowed_services={
                "demo": [
                    {"id": "status", "method": "GET", "path": "/api/status", "semantics": "read_only"},
                    {"id": "redir", "method": "GET", "path": "/api/redir", "semantics": "read_only"},
                ]
            },
        )
        assert tok.startswith("bhn_")
        # 持久化文件绝不含明文 token
        assert tok not in store.read_text(encoding="utf-8")

        # 授权路由成功
        r1 = await hub.call_service("fedora-box", "demo", "GET", "/api/status")
        assert r1.status == 200 and r1.json()["from"] == "direct"
        assert r1.transport == "direct"

        # 3xx 不自动跟随
        r2 = await hub.call_service("fedora-box", "demo", "GET", "/api/redir")
        assert r2.status == 302

        # 未授权路径拦截
        with pytest.raises(NodeCallError) as ei:
            await hub.call_service("fedora-box", "demo", "GET", "/api/secret")
        assert ei.value.code == "FORBIDDEN_ROUTE"

        # 重载持久化后令牌哈希仍可验证
        hub2 = NodeHub(store)
        assert hub2.authenticate_token(tok).node_id == rec.node_id
    finally:
        await runner.cleanup()


class _FakeWs:
    """进程内模拟 WebSocket，用于验证 Reverse WS 会话接管、并发转发与 OUTCOME_UNKNOWN。"""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed = False

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self, code: int = 1000) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_reverse_ws_generation_eviction_outcome_unknown_and_agentmeter_node_uri(tmp_path):
    """验证 Reverse WS 休眠重连旧会话驱逐、非幂等断连 OUTCOME_UNKNOWN 与 AgentMeter node:// 透明调用。"""
    node_hub.configure_store(tmp_path / "nodes.json")
    try:
        rec, tok = node_hub.register_node(
            node_id="win-pc",
            title="Windows 主力机",
            trust_tier="managed_node",
            transport_mode="reverse_ws",
            allowed_services={
                "agentmeter": [
                    {"id": "status", "method": "GET", "path": "/api/botheart/v1/status", "semantics": "read_only"},
                    {"id": "trigger", "method": "POST", "path": "/api/botheart/v1/trigger", "semantics": "non_idempotent"},
                ]
            },
        )
        assert node_hub.authenticate_token(tok).node_id == "win-pc"

        services_decl = [
            {
                "id": "agentmeter",
                "type": "http_service",
                "routes": [
                    {"id": "status", "method": "GET", "path": "/api/botheart/v1/status", "semantics": "read_only"},
                    {"id": "trigger", "method": "POST", "path": "/api/botheart/v1/trigger", "semantics": "non_idempotent"},
                ],
            }
        ]

        # 1. 建立会话 generation=1，随后模拟休眠唤醒连上 generation=2 -> 旧会话被立刻驱逐
        ws1 = _FakeWs()
        sess1 = await node_hub.attach_ws_session(rec, ws1, instance_id="i1", agent_version="1.0.0", services_raw=services_decl)
        assert sess1.generation == 1
        ws2 = _FakeWs()
        sess2 = await node_hub.attach_ws_session(rec, ws2, instance_id="i2", agent_version="1.0.0", services_raw=services_decl)
        assert sess2.generation == 2
        assert ws1.closed is True

        # 2. 模拟 AgentMeterClient("node://win-pc/agentmeter", "") 走 Reverse WS 透明读状态
        am_payload = {
            "services": {"claude": {"today": {"requests": 5, "total": 12000, "errors": 0, "sessions": 1, "active": 1, "waiting": 0, "failed": 0}}},
            "totals": {"today": {"requests": 5, "total": 12000, "errors": 0, "sessions": 1, "active": 1, "waiting": 0, "failed": 0}},
        }

        async def _reply_when_sent():
            for _ in range(50):
                if ws2.sent:
                    req = ws2.sent[-1]
                    sess2.handle_incoming({
                        "v": 1,
                        "type": "http_response",
                        "request_id": req["request_id"],
                        "status": 200,
                        "headers": {"content-type": "application/json"},
                        "body_b64": base64.b64encode(json.dumps(am_payload).encode("utf-8")).decode("ascii"),
                    })
                    return
                await asyncio.sleep(0.01)

        responder = asyncio.create_task(_reply_when_sent())
        client = AgentMeterClient("node://win-pc/agentmeter", "")
        snap = await client.status()
        await responder
        assert snap["totals"]["today"]["requests"] == 5

        # 3. 非幂等写请求在途时连接断开 -> 必须返回 OUTCOME_UNKNOWN（禁止重试）
        async def _drop_midflight():
            for _ in range(50):
                if len(ws2.sent) >= 2:
                    await node_hub.detach_ws_session(sess2, reason="network_drop")
                    return
                await asyncio.sleep(0.01)

        dropper = asyncio.create_task(_drop_midflight())
        with pytest.raises(NodeCallError) as ei:
            await node_hub.call_service("win-pc", "agentmeter", "POST", "/api/botheart/v1/trigger", json_body={"go": True})
        await dropper
        assert ei.value.code == "OUTCOME_UNKNOWN"
        assert ei.value.outcome_unknown is True
    finally:
        node_hub.clear()


@pytest.mark.asyncio
async def test_nodes_api_ws_auth_and_feature_center_card(tmp_path, monkeypatch):
    """验证节点管理 REST API、WS 认证边界（禁 Query 传令牌）及功能中心声明式卡片。"""
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "admin_token", "p3-nodes-admin-token")
    monkeypatch.setattr(settings, "sandbox_enabled", False)
    monkeypatch.setattr(settings, "napcat_enabled", False)
    monkeypatch.setattr(settings, "qqbot_enabled", False)
    monkeypatch.setattr(settings, "llm_mock", True)
    monkeypatch.setattr(settings, "owner_binding", "qq:owner-p3")

    db = DB(tmp_path / "botheart.db")
    await db.init()
    await db.close()

    app = create_app()
    hdr = {"Authorization": "Bearer p3-nodes-admin-token"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. 注册节点 & 获取一次性令牌
            created = await client.post(
                "/api/nodes",
                headers=hdr,
                json={"node_id": "lab-win", "title": "实验室主机", "transport_mode": "reverse_ws"},
            )
            assert created.status_code == 200
            tok = created.json()["token"]
            assert tok.startswith("bhn_")

            # 2. 功能中心声明式卡片自动出现（零前端代码）
            card = await client.get("/api/extensions/nodes/card", headers=hdr)
            assert card.status_code == 200
            assert card.json()["metrics"][0]["value"] == "1"
            assert card.json()["rows"][0]["title"] == "实验室主机"

            # 3. 令牌轮换 & 删除节点
            rot = await client.post("/api/nodes/lab-win/rotate-token", headers=hdr)
            assert rot.status_code == 200 and rot.json()["token"] != tok
            deleted = await client.delete("/api/nodes/lab-win", headers=hdr)
            assert deleted.status_code == 200
            assert (await client.get("/api/nodes", headers=hdr)).json()["nodes"] == []

    # 4. 真实 WebSocket 端点握手校验（拒绝 Query token，接受 Bearer token + hello -> welcome）
    with TestClient(app) as tc:
        # 注册节点
        r = tc.post("/api/nodes", headers=hdr, json={"node_id": "ws-node", "title": "WS节点", "transport_mode": "reverse_ws"})
        assert r.status_code == 200
        node_tok = r.json()["token"]

        # Query 传令牌被拒
        with pytest.raises(Exception):
            with tc.websocket_connect(f"/api/nodes/ws?token={node_tok}"):
                pass

        # Header Bearer 正常握手
        with tc.websocket_connect("/api/nodes/ws", headers={"Authorization": f"Bearer {node_tok}"}) as ws:
            ws.send_text(json.dumps({
                "v": 1,
                "type": "hello",
                "node_id": "ws-node",
                "instance_id": "inst-ws",
                "agent_version": "1.0.0",
                "services": [{"id": "svc1", "type": "http_service", "routes": [{"id": "ping", "method": "GET", "path": "/ping", "semantics": "read_only"}]}],
            }))
            welcome = json.loads(ws.receive_text())
            assert welcome["type"] == "welcome"
            assert welcome["generation"] == 1
            assert welcome["session_id"].startswith("sess-")
