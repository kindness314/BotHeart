"""Regression tests for P0-P2 performance & concurrency optimizations discovered by 6-layer stress testing."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import ImageFont

from botheart.adapters.qqbot.gateway import QQBotGateway
from botheart.core.db import DB
from botheart.core.nodes import NodeCallError, NodeHub
from botheart.tasks.image import render_task_group
from desktop.panel_proxy import PanelProxy


@pytest.mark.asyncio
async def test_sqlite_mixed_transaction_and_standalone_writes_zero_locked_errors(tmp_path):
    db = DB(str(tmp_path / "rw.db"))
    await db.init()
    try:
        async def tx_worker(wid: int) -> None:
            for i in range(15):
                async with db.transaction():
                    await db.execute(
                        "INSERT INTO messages(id, channel_key, role, content, sender_id, ts) VALUES(?,?,?,?,?,?)",
                        (f"tx_{wid}_{i}", "qq:private:u1", "user", "tx", "u1", time.time()),
                    )

        async def write_worker(wid: int) -> None:
            for i in range(15):
                await db.execute(
                    "INSERT INTO messages(id, channel_key, role, content, sender_id, ts) VALUES(?,?,?,?,?,?)",
                    (f"wr_{wid}_{i}", "qq:private:u1", "user", "wr", "u1", time.time()),
                )

        async def read_worker() -> None:
            for _ in range(30):
                await db.query("SELECT id FROM messages ORDER BY ts DESC LIMIT 10")

        await asyncio.gather(
            *(tx_worker(i) for i in range(6)),
            *(write_worker(i) for i in range(6)),
            *(read_worker() for _ in range(4)),
        )
        row = await db.query_one("SELECT COUNT(*) AS c FROM messages")
        assert row is not None and int(row["c"]) == 180
    finally:
        await db.close()


def test_task_board_renders_40_tasks_and_keeps_overflow_guards(tmp_path):
    font_path = tmp_path / "board.ttf"
    font_path.write_bytes(ImageFont.load_default().path.getvalue())
    tasks40 = [
        {
            "id": f"T-{i:04d}",
            "title": f"Task item #{i} with two-line title content for layout verification",
            "status": "todo",
            "priority": "normal",
            "assignee_name": "Alice",
            "tags": [f"模块{(i % 4) + 1}"],
            "due_at": 0,
        }
        for i in range(40)
    ]
    stats = {"total": 40, "counts": {"todo": 40}, "assigned": 40, "unassigned": 0, "overdue": 0}
    png = render_task_group(stats, tasks40, project="BotHeart", title="All", font_path=font_path)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")

    with pytest.raises(ValueError):
        render_task_group(stats, tasks40 + [tasks40[0]], project="BotHeart", title="All", font_path=font_path)
    with pytest.raises(ValueError):
        render_task_group(
            stats, [dict(tasks40[0], title="line\n" * 400)], project="BotHeart", title="All", font_path=font_path
        )


@pytest.mark.asyncio
async def test_qqbot_gateway_throttles_overload_drop_warnings(caplog):
    gw = QQBotGateway(
        token_fn=AsyncMock(return_value="tok"),
        gateway_url_fn=AsyncMock(return_value="wss://127.0.0.1"),
        on_event=AsyncMock(),
    )
    # Pre-fill 512 active lanes
    for i in range(512):
        gw._event_lanes[("group", f"g_{i}")] = SimpleNamespace(events=[], worker=None)

    with caplog.at_level(logging.WARNING, logger="botheart.adapters.qqbot.gateway"):
        for j in range(50):
            gw._queue_event("GROUP_AT_MESSAGE_CREATE", {"group_openid": f"overflow_{j}", "id": f"e_{j}"})

    drop_logs = [r for r in caplog.records if "活跃会话通道达到上限" in r.getMessage()]
    assert len(drop_logs) == 1
    assert gw._lane_drop_count == 49


@pytest.mark.asyncio
async def test_node_hub_read_only_short_queue_and_write_fail_fast(tmp_path):
    hub = NodeHub(tmp_path / "nodes.json")
    rec, _ = hub.register_node(
        node_id="n1",
        title="N1",
        allowed_services={
            "svc": [
                {"id": "ro", "method": "GET", "path": "/api/s", "semantics": "read_only"},
                {"id": "wr", "method": "POST", "path": "/api/do", "semantics": "non_idempotent"},
            ]
        },
    )

    class DelayedWS:
        def __init__(self, delay: float) -> None:
            self.delay = delay
            self.sess = None
            self.ok_b64 = base64.b64encode(b"ok").decode("ascii")

        async def send_text(self, raw: str) -> None:
            rid = json.loads(raw)["request_id"]
            asyncio.get_running_loop().call_later(
                self.delay,
                self.sess.handle_incoming,
                {
                    "type": "http_response",
                    "request_id": rid,
                    "status": 200,
                    "headers": {"content-type": "text/plain"},
                    "body_b64": self.ok_b64,
                },
            )

        async def close(self, code: int = 1000) -> None:
            pass

    ws = DelayedWS(0.03)
    ws.sess = await hub.attach_ws_session(
        rec,
        ws,
        instance_id="i1",
        agent_version="1.0",
        services_raw=[
            {
                "id": "svc",
                "kind": "http",
                "healthy": True,
                "routes": [
                    {"id": "ro", "method": "GET", "path": "/api/s", "semantics": "read_only"},
                    {"id": "wr", "method": "POST", "path": "/api/do", "semantics": "non_idempotent"},
                ],
            }
        ],
    )

    # 16 concurrent read_only calls succeed cleanly through bounded short queue (max_concurrency=8)
    ro_res = await asyncio.gather(*(hub.call_service("n1", "svc", "GET", "/api/s") for _ in range(16)))
    assert all(r.status == 200 for r in ro_res)

    # Non-idempotent writes > max_concurrency still fail fast with OVERLOADED
    ws.delay = 0.25
    wr_res = await asyncio.gather(
        *(hub.call_service("n1", "svc", "POST", "/api/do") for _ in range(12)),
        return_exceptions=True,
    )
    overloaded = [r for r in wr_res if isinstance(r, NodeCallError) and r.code == "OVERLOADED"]
    assert len(overloaded) == 4


def test_panel_proxy_client_headers_strips_duplicate_date_and_server():
    proxy = PanelProxy(static_dir=None, api_url="http://127.0.0.1:8080")
    fake_upstream = SimpleNamespace(
        status=200,
        headers={
            "Content-Type": "application/json",
            "Date": "Thu, 17 Dec 2026 00:00:00 GMT",
            "Server": "uvicorn",
            "Cache-Control": "no-store",
        },
    )
    out = proxy._client_headers(fake_upstream)
    names = [k.decode("latin-1").lower() for k, _ in out]
    assert "date" not in names
    assert "server" not in names
    assert "content-type" in names
    assert "cache-control" in names
