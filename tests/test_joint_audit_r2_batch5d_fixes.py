"""Round 2 联合审计 Batch 5D（并发、资源与跨端契约：P1-6 / P1-7 / P1-8 / P1-9 / P1-10）真实行为回归测试。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from botheart.adapters.qqbot.gateway import (
    QQBotGateway,
    _CONTROL_EVENT_TYPES,
    _MAX_CONTROL_LANE_EVENTS,
)
from botheart.core.nodes import (
    NodeCallError,
    NodeHub,
    NodeHttpResponse,
    NodeRouteRule,
    _MAX_JSON_RESPONSE_BYTES,
    _ReverseWsSession,
)

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.asyncio
async def test_node_hub_welcome_window_blocks_resurrection_on_token_rotation_and_delete(tmp_path):
    """P1-6：在 welcome 发送挂起期间轮换令牌或删除节点，旧连接不得复活成为活跃会话。"""
    hub = NodeHub(store_path=tmp_path / "nodes.json")
    rec, old_token = hub.register_node(node_id="branch-r2", title="Branch", transport_mode="reverse_ws")

    welcome_started = asyncio.Event()
    allow_welcome_finish = asyncio.Event()
    closed_reasons: list[str] = []

    class SlowWelcomeWS:
        async def send_text(self, text: str) -> None:
            welcome_started.set()
            await allow_welcome_finish.wait()

        async def close(self, code: int = 1000, reason: str = "") -> None:
            closed_reasons.append(reason)

    attach_task = asyncio.create_task(
        hub.attach_ws_session(
            rec,
            SlowWelcomeWS(),
            instance_id="inst-1",
            agent_version="1.0",
            services_raw=[],
            token=old_token,
            welcome_limits={"max_concurrency": 4},
        )
    )
    await asyncio.wait_for(welcome_started.wait(), timeout=2.0)

    # 模拟 welcome 挂起期间发生令牌轮换（等待同一节点锁，完成后旧会话必须被阻断）
    rotate_task = asyncio.create_task(hub.rotate_token("branch-r2"))
    await asyncio.sleep(0.02)
    assert not rotate_task.done(), "rotate_token 必须与 attach_ws_session 共享节点锁互斥"

    allow_welcome_finish.set()
    await attach_task
    new_token = await rotate_task
    assert new_token != old_token
    assert hub._sessions.get("branch-r2") is None, "轮换后旧令牌会话必须已从 _sessions 移除"

    # 二次场景：直接验证在 send_json 让出事件循环后若 _nodes 中令牌已变（如外部突变），attach 立即拒绝
    rec2, tok2 = hub.register_node(node_id="branch-r3", title="Branch3", transport_mode="reverse_ws")

    class MutatingWS:
        async def send_text(self, text: str) -> None:
            hub._nodes["branch-r3"].enabled = False

        async def close(self, code: int = 1000, reason: str = "") -> None:
            closed_reasons.append(reason)

    with pytest.raises(PermissionError, match="被删除或令牌已轮换"):
        await hub.attach_ws_session(
            rec2,
            MutatingWS(),
            instance_id="inst-2",
            agent_version="1.0",
            services_raw=[],
            token=tok2,
            welcome_limits={"max_concurrency": 4},
        )
    assert hub._sessions.get("branch-r3") is None
    await hub.close()


@pytest.mark.asyncio
async def test_reverse_ws_timeout_cancel_is_bounded_and_releases_slot():
    """P1-7：Reverse WS 超时发送 cancel 若对端写挂死，必须在短超时内释放并发槽位防永久泄漏。"""
    sent_count = 0

    class WedgedOnCancelWS:
        async def send_text(self, text: str) -> None:
            nonlocal sent_count
            sent_count += 1
            if sent_count >= 2:
                # 模拟 cancel 帧写挂死
                await asyncio.Future()

        async def close(self, code: int = 1000, reason: str = "") -> None:
            pass

    sess = _ReverseWsSession(
        "n1",
        WedgedOnCancelWS(),
        session_id="s1",
        generation=1,
        instance_id="i1",
        agent_version="1.0",
        declared_services={},
        max_concurrency=1,
    )
    route = NodeRouteRule(id="r1", method="GET", path="/ping", semantics="read_only")
    with pytest.raises(NodeCallError) as exc_info:
        await asyncio.wait_for(
            sess.dispatch_http(
                service="svc",
                route=route,
                method="GET",
                path="/ping",
                query={},
                headers={},
                body=b"",
                timeout_s=0.15,
            ),
            timeout=3.0,
        )
    assert exc_info.value.code == "UPSTREAM_TIMEOUT"
    assert sess._active_slots == 0, "cancel 写挂死后并发槽位必须按时释放"


def test_node_http_response_json_enforces_1mib_parse_budget():
    """P1-7：即使远端错误声明 Content-Type，NodeHttpResponse.json() 仍硬限制 1 MiB 解析上限。"""
    big = NodeHttpResponse(
        status=200,
        headers={"content-type": "text/plain"},
        body=b'"' + (b"a" * _MAX_JSON_RESPONSE_BYTES) + b'"',
        route_id="r1",
        semantics="read_only",
        transport="direct",
    )
    with pytest.raises(NodeCallError) as exc_info:
        big.json()
    assert exc_info.value.code == "RESPONSE_TOO_LARGE"


@pytest.mark.asyncio
async def test_qqbot_gateway_control_lane_is_bounded_and_includes_group_toggles():
    """P1-8：QQBot 控制事件包含群主动开关且全控制洪峰下队列严格受硬上限约束。"""
    assert "GROUP_MSG_REJECT" in _CONTROL_EVENT_TYPES
    assert "GROUP_MSG_RECEIVE" in _CONTROL_EVENT_TYPES

    gw = QQBotGateway(
        token_fn=AsyncMock(return_value="tok"),
        gateway_url_fn=AsyncMock(return_value="wss://example.test"),
        on_event=AsyncMock(),
    )
    blocker = asyncio.Event()

    async def slow_worker(key, lane):
        await blocker.wait()

    gw._event_worker = slow_worker  # type: ignore[method-assign]
    for i in range(300):
        ev = "GROUP_MSG_REJECT" if i % 2 == 0 else "GROUP_MSG_RECEIVE"
        gw._queue_event(ev, {"group_openid": "g1", "seq": i})

    lane = gw._event_lanes[("group", "g1")]
    assert len(lane.events) <= _MAX_CONTROL_LANE_EVENTS
    # 对非合并控制事件洪峰（GROUP_ADD_ROBOT）同样有硬上界
    for i in range(300):
        gw._queue_event("GROUP_ADD_ROBOT", {"group_openid": "g2", "seq": i})
    lane2 = gw._event_lanes[("group", "g2")]
    assert len(lane2.events) <= _MAX_CONTROL_LANE_EVENTS
    blocker.set()
    await asyncio.gather(*(l.worker for l in gw._event_lanes.values() if l.worker), return_exceptions=True)


def test_proxy_templates_allow_32mib_escaped_upload_only_on_attachments_route():
    """P1-9：Caddy 与 HAProxy 模板仅对 /companion/v1/attachments 放宽至 32 MiB+，其余路由维持 24 MiB。"""
    caddy = (ROOT / "deploy" / "caddy" / "Caddyfile.template").read_text(encoding="utf-8")
    haproxy = (ROOT / "deploy" / "haproxy" / "botheart-gateway.cfg.template").read_text(encoding="utf-8")

    assert "/companion/v1/attachments" in caddy
    assert "max_size 33MiB" in caddy
    assert "max_size 24MB" in caddy
    # 确认全局顶层不再存在早于 handle 执行的 request_body 24MB
    assert caddy.index("handle @bad_path") < caddy.index("handle @companion_upload") < caddy.index("max_size 24MB")

    assert "acl is_upload    path /companion/v1/attachments" in haproxy
    assert "gt 33558528" in haproxy
    assert "gt 25165824" in haproxy
