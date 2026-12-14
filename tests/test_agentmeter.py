"""Tests for AgentMeter read-only monitoring integration (Client, Web, Companion, QQ & optional alerts)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from botheart.agentmeter import AgentMeterClient, AgentMeterError, format_agentmeter_summary, summarize_agentmeter_snapshot
from botheart.config import settings
from botheart.core.db import DB
from botheart.core.extensions import extensions as global_extensions
from botheart.identity.companion import CompanionDevices
from botheart.plugins.base import PluginContext
from botheart.plugins.builtin import agentmeter as am_plugin
from botheart.plugins.loader import PluginLoader
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, text_segment
from botheart.web.api import WebDeps, create_api_router
from botheart.web.companion import companion_router


async def _start_fake_agentmeter(token: str):
    state = {
        "unavailable": False,
        "payload": {
            "version": 1,
            "generated_at": 1797240000000,
            "services": {
                "llm": {
                    "usage": {
                        "omp": {"prompt": 12000, "completion": 3500, "cached_prompt": 4000, "calls": 18, "errors": 1},
                        "codex": {"prompt": 8000, "completion": 2000, "cached_prompt": 1000, "calls": 9, "errors": 0},
                    }
                },
                "omp_see": {
                    "status": "active",
                    "today": {
                        "from": 1797200000000,
                        "to": 1797286399999,
                        "total": 25500,
                        "input": 20000,
                        "output": 5500,
                        "known": 25500,
                        "requests": 28,
                        "errors": 1,
                        "sessions": 4,
                        "active": 1,
                        "waiting": 1,
                        "unverified": 0,
                        "failed": 0,
                        "carried": 0,
                    },
                    "tools": {
                        "omp": {"total": 15500, "requests": 19, "errors": 1, "sessions": 2, "active": 1, "waiting": 0, "failed": 0, "unverified": 0},
                        "codex": {"total": 10000, "requests": 9, "errors": 0, "sessions": 2, "active": 0, "waiting": 1, "failed": 0, "unverified": 0},
                    },
                    "live": {
                        "tokens_5m": 4200,
                        "output_5m": 900,
                        "output_per_second": 42.6,
                        "tokens_1h": 18000,
                        "tokens_24h": 25500,
                    },
                },
            },
        },
    }

    expected_host_holder = {"host": ""}

    async def status_handler(req: web.Request):
        if "Origin" in req.headers or req.headers.get("Host") != expected_host_holder["host"]:
            return web.json_response({"error": "forbidden"}, status=403)
        if req.headers.get("Authorization") != f"Bearer {token}":
            return web.json_response({"error": "unauthorized"}, status=401)
        if state["unavailable"]:
            return web.json_response({"error": "unavailable"}, status=503)
        return web.json_response(state["payload"], headers={"Cache-Control": "no-store"})

    app = web.Application()
    app.router.add_get("/api/botheart/v1/status", status_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    expected_host_holder["host"] = f"127.0.0.1:{port}"
    return runner, f"http://127.0.0.1:{port}", expected_host_holder["host"], state


@pytest.mark.asyncio
async def test_agentmeter_client_protocol_and_three_surfaces(tmp_path, monkeypatch):
    token = "a" * 40
    admin_token = "botheart-admin-secret-agentmeter-test"
    runner, url, host_hdr, state = await _start_fake_agentmeter(token)
    db = DB(tmp_path / "am.db")
    await db.init()
    global_extensions.clear()
    am_plugin._prev_waiting = 0
    am_plugin._prev_failed = 0
    try:
        # 1) Client enforces exact Host header & Bearer token & 503 handling
        bad_host = AgentMeterClient(url, token, host_header="evil.example:7318")
        with pytest.raises(AgentMeterError, match="403"):
            await bad_host.status()

        bad_tok = AgentMeterClient(url, "wrong-token", host_header=host_hdr)
        with pytest.raises(AgentMeterError, match="401"):
            await bad_tok.status()

        client = AgentMeterClient(url, token, host_header=host_hdr)
        raw = await client.status()
        view = summarize_agentmeter_snapshot(raw)
        assert view["health"] == "waiting"
        assert view["today"]["total_fmt"] == "25.5K"
        assert view["live"]["output_per_second"] == 42.6
        txt = format_agentmeter_summary(view, alerts_enabled=False)
        assert "有会话等待确认" in txt and "42.6 tok/s" in txt

        # 2) Wire into BotHeart (Web + Companion + QQ + optional alerts)
        ch_owner = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner1")
        ch_group = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.GROUP, channel_id="grp1")
        monkeypatch.setattr(settings, "admin_token", admin_token)
        monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
        monkeypatch.setattr(settings, "agentmeter_endpoint", url)
        monkeypatch.setattr(settings, "agentmeter_token", token)
        monkeypatch.setattr(settings, "agentmeter_host", host_hdr)
        monkeypatch.setattr(settings, "agentmeter_owner_channel", ch_owner.key())
        monkeypatch.setattr(settings, "agentmeter_alert_enabled", False)

        loader = PluginLoader(db, lambda: PluginContext(bus=None, db=db, llm=None, adapters=None, memory_store=None))
        await loader.load_all()
        assert "agentmeter" in loader._plugins

        await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_owner", "Owner"))
        await db.execute("INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)", ("p_owner", "qqbot", "owner1"))
        devices = CompanionDevices(db)
        dev_tok = await devices.redeem(await devices.issue("qqbot", "owner1"), label="OwnerPhone")

        app = FastAPI()
        deps = WebDeps(db=db, llm=SimpleNamespace(mock=True), settings=settings, plugins=loader)
        app.include_router(create_api_router(deps))
        app.include_router(companion_router(db, SimpleNamespace()))

        def _http_checks():
            with TestClient(app) as tc:
                hdr = {"Authorization": f"Bearer {admin_token}"}
                # Web panel & JS asset
                rp = tc.get("/api/extensions/panels", headers=hdr)
                assert rp.status_code == 200
                assert any(p["id"] == "agentmeter" for p in rp.json()["panels"])
                rj = tc.get("/api/extensions/agentmeter/asset/panel.js", headers=hdr)
                assert rj.status_code == 200
                assert "schedulePoll" in rj.text

                # Web status + alerts toggle
                rs = tc.get("/api/ext/agentmeter/status", headers=hdr)
                assert rs.status_code == 200
                assert rs.json()["reachable"] is True
                assert rs.json()["alerts_enabled"] is False
                assert rs.json()["view"]["today"]["waiting"] == 1

                ra = tc.post("/api/ext/agentmeter/alerts", headers=hdr, json={"enabled": True})
                assert ra.status_code == 200
                assert ra.json()["alerts_enabled"] is True

                # Android Companion declarative card & alert toggle
                c_hdr = {"Authorization": f"Bearer {dev_tok}"}
                rc_list = tc.get("/companion/v1/extensions/cards", headers=c_hdr)
                assert rc_list.status_code == 200
                assert any(c["id"] == "agentmeter" for c in rc_list.json()["cards"])

                rc_card = tc.get("/companion/v1/extensions/agentmeter/card", headers=c_hdr)
                assert rc_card.status_code == 200
                card = rc_card.json()
                assert card["reachable"] is True
                assert card["active_running"] is True
                assert card["banner"]["tone"] == "partial"

                rc_act = tc.post("/companion/v1/extensions/agentmeter/actions/toggle_alerts", headers=c_hdr, json={"enabled": False})
                assert rc_act.status_code == 200
                assert rc_act.json()["ok"] is True

        await asyncio.to_thread(_http_checks)

        # 3) QQ tools enforce owner-private & optional alerts poll_once respects toggle + dedup
        sent: list[str] = []

        async def _send_text(_ch, text):
            sent.append(text)

        msg_owner = ChatMessage(
            platform=Platform.QQBOT, channel=ch_owner, sender_id="owner1", sender_name="Owner",
            raw_text="agent状态", segments=[text_segment("agent状态")],
        )
        msg_stranger = ChatMessage(
            platform=Platform.QQBOT, channel=ch_group, sender_id="other", sender_name="Other",
            raw_text="agent状态", segments=[text_segment("agent状态")],
        )
        ctx_owner = SimpleNamespace(db=db, send_text=_send_text, is_owner=AsyncMock(return_value=True), msg=msg_owner)
        ctx_stranger = SimpleNamespace(db=db, send_text=_send_text, is_owner=AsyncMock(return_value=False), msg=msg_stranger)

        assert "操作失败" in await am_plugin.tool_agentmeter_status(ctx_stranger)
        st_txt = await am_plugin.tool_agentmeter_status(ctx_owner)
        assert "25.5K" in st_txt

        # Alerts currently OFF -> poll_once sends nothing
        await am_plugin.poll_once(ctx_owner)
        assert sent == []

        # Enable alerts -> poll_once alerts once for waiting=1, then deduplicates
        await am_plugin.tool_agentmeter_set_alerts(ctx_owner, True)
        await am_plugin.poll_once(ctx_owner)
        assert len(sent) == 1
        assert "等待你确认" in sent[0]
        await am_plugin.poll_once(ctx_owner)
        assert len(sent) == 1

        # 503 unavailable cleanly reported without raising
        state["unavailable"] = True
        st_unavail = await am_plugin.tool_agentmeter_status(ctx_owner)
        assert "503" in st_unavail or "暂停" in st_unavail
    finally:
        await loader.set_enabled("agentmeter", False)
        global_extensions.clear()
        await db.close()
        await runner.cleanup()
