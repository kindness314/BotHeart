"""Cycle 2 security, regression, and reliability verification tests."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from botheart.anyrouter_checkin import _build_browser_checkin_script, load_cookie_credential, validate_site_origin
from botheart.core.approval import ApprovalService
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.identity.bedtime_presence import record_bedtime_presence
from botheart.identity.resolver import IdentityResolver
from botheart.memory.scope import visible_channels
from botheart.plugins.builtin import plugin_bridge, public_reader, workbench
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform
from botheart.web.body_limits import _ext_console_cookie_authorized
from botheart.web.extensions_routes import _console_cookie_value, _validate_console_subpath
from desktop.desktop_app import is_allowed_external_url, verify_remote_hub
from desktop.panel_proxy import PanelProxy


def test_body_limit_accepts_valid_ext_console_cookie():
    tok = "secret-admin-token-123"
    ext_id = "maa"
    cookie_val = _console_cookie_value(tok, ext_id, int(time.time()) + 300)
    scope = {
        "type": "http",
        "method": "POST",
        "path": f"/ext-console/{ext_id}/upload",
        "headers": [(b"cookie", f"bh_ext_console={cookie_val}".encode())],
    }
    assert _ext_console_cookie_authorized(scope, tok, ext_id) is True
    assert _ext_console_cookie_authorized(scope, tok, "other_ext") is False
    expired_val = _console_cookie_value(tok, ext_id, int(time.time()) - 10)
    expired_scope = {
        "type": "http",
        "method": "POST",
        "path": f"/ext-console/{ext_id}/upload",
        "headers": [(b"cookie", f"bh_ext_console={expired_val}".encode())],
    }
    assert _ext_console_cookie_authorized(expired_scope, tok, ext_id) is False


def test_ext_console_subpath_traversal_blocked():
    assert _validate_console_subpath("api/status") is True
    assert _validate_console_subpath("../api/status") is False
    assert _validate_console_subpath("a/%2e%2e/b") is False
    assert _validate_console_subpath("a\\b") is False
    assert _validate_console_subpath("a\x00b") is False


def test_workbench_has_channel_type_import_and_is_self_guard():
    assert workbench.ChannelType is ChannelType
    msg = ChatMessage(
        id="m1",
        platform=Platform.QQ,
        channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
        sender_id="10001",
        sender_name="bot",
        content="/workbench",
        is_self=True,
    )
    fake_identity = SimpleNamespace(resolve=lambda *a, **kw: asyncio.sleep(0, result=SimpleNamespace(id="p1")))
    fake_bench = SimpleNamespace()
    ctx = SimpleNamespace(
        msg=msg,
        identity=fake_identity,
        orchestrator=SimpleNamespace(workbench=fake_bench, identity=fake_identity),
        is_owner=lambda m: asyncio.sleep(0, result=True),
    )
    out = json.loads(asyncio.run(workbench.workbench(ctx, action="create", title="t", contact_requested=True)))
    assert "error" in out and "拥有者私聊" in out["error"]


def test_plugin_bridge_strict_readonly_allowlist():
    assert "check" in plugin_bridge._READONLY_SUBCOMMAND_ALLOWLIST["douyin_watch"]
    assert "send" not in plugin_bridge._READONLY_SUBCOMMAND_ALLOWLIST["douyin_watch"]
    assert "login" not in plugin_bridge._READONLY_SUBCOMMAND_ALLOWLIST["douyin_watch"]
    assert "status" in plugin_bridge._READONLY_SUBCOMMAND_ALLOWLIST["anyrouter_checkin"]
    assert "now" not in plugin_bridge._READONLY_SUBCOMMAND_ALLOWLIST["anyrouter_checkin"]
    assert "晨报开启" in plugin_bridge._BLOCKED_SUBCOMMANDS["life_plan"]
    assert "晨报关闭" in plugin_bridge._BLOCKED_SUBCOMMANDS["life_plan"]


def test_approval_rejects_empty_allowed_approvers_sentinel(tmp_path):
    async def _run():
        db = DB(str(tmp_path / "approval.db"))
        await db.init()
        try:
            mgr = ApprovalService(db, EventBus())
            ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="1")
            await mgr.request("act", {}, ch, "u1", "User")
            pending = await db.query("SELECT id FROM approvals WHERE status='pending'")
            assert len(pending) == 1
            aid = pending[0]["id"]
            assert await mgr.decide(aid, "approve", "owner1", consent_message_ids=[""]) is False
            assert await mgr.decide(aid, "approve", "owner1", consent_message_ids=[]) is False
            with pytest.raises(ValueError):
                await mgr.decide(aid, "invalid_action", "owner1")
        finally:
            await db.close()

    asyncio.run(_run())


def test_public_reader_blocks_ipv6_nat64():
    assert public_reader._public_ip("64:ff9b::7f00:1") is False
    assert public_reader._public_ip("64:ff9b:1::a00:1") is False
    assert public_reader._public_ip("8.8.8.8") is True


def test_anyrouter_origin_and_checkin_path_validation(tmp_path):
    assert validate_site_origin("https://anyrouter.top/") == "https://anyrouter.top"
    with pytest.raises(ValueError):
        validate_site_origin("https://user:pass@anyrouter.top")
    with pytest.raises(ValueError):
        _build_browser_checkin_script("https://anyrouter.top", "", "https://evil.example/steal")
    assert "/api/user/checkin" in _build_browser_checkin_script("https://anyrouter.top", "", "/api/user/checkin")
    # Ensure load_cookie_credential handles invalid/missing file without FD double-close
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("not-json", encoding="utf-8")
    with pytest.raises(ValueError):
        load_cookie_credential(bad_file)


def test_memory_scope_denies_cross_person_private_channel(tmp_path):
    async def _run():
        db = DB(str(tmp_path / "scope.db"))
        await db.init()
        try:
            resolver = IdentityResolver(db)
            p1 = (await resolver.resolve(Platform.QQ, "111", "Alice")).id
            p2 = (await resolver.resolve(Platform.QQ, "222", "Bob")).id
            assert await visible_channels(db, p2, "qq:private:111") == []
            assert "qq:private:111" in await visible_channels(db, p1, "qq:private:111")
        finally:
            await db.close()

    asyncio.run(_run())


def test_identity_resolver_blocks_manual_companion_bind_and_resets_owner_on_transfer(tmp_path):
    async def _run():
        db = DB(str(tmp_path / "id.db"))
        await db.init()
        try:
            resolver = IdentityResolver(db)
            p1 = (await resolver.resolve(Platform.QQ, "1001", "Owner")).id
            p2 = (await resolver.resolve(Platform.QQ, "2002", "Other")).id
            await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qq' AND external_id='1001'")
            with pytest.raises(ValueError):
                await resolver.bind(p1, Platform.COMPANION, "dev-1")
            await resolver.bind(p2, Platform.QQ, "1001")
            row = await db.query_one("SELECT person_id, is_owner FROM bindings WHERE platform='qq' AND external_id='1001'")
            assert row is not None
            assert row["person_id"] == p2
            assert row["is_owner"] == 0
        finally:
            await db.close()

    asyncio.run(_run())


def test_bedtime_presence_preserves_early_manual_sleep_cycle(tmp_path):
    async def _run():
        db = DB(str(tmp_path / "bedtime.db"))
        await db.init()
        try:
            # 22:10 Asia/Shanghai (before 23:00 bedtime start, inside 90-min pre-window)
            t_manual = 1797257400.0  # 2026-12-14 22:10:00 +08:00
            st1 = await record_bedtime_presence(
                db,
                "companion:private:p1",
                enabled=True,
                in_use=False,
                manual_sleep=True,
                bedtime_start_min=23 * 60,
                bedtime_end_min=7 * 60,
                suppress_after_sec=600,
                screen_off_since=t_manual - 700,
                now=t_manual,
            )
            assert st1["manual_sleep_cycle"]
            # Follow-up normal screen-off heartbeat 2 minutes later (still pre-window) must preserve manual_sleep_cycle
            st2 = await record_bedtime_presence(
                db,
                "companion:private:p1",
                enabled=True,
                in_use=False,
                manual_sleep=False,
                bedtime_start_min=23 * 60,
                bedtime_end_min=7 * 60,
                suppress_after_sec=600,
                screen_off_since=t_manual - 700,
                now=t_manual + 120,
            )
            assert st2["manual_sleep_cycle"] == st1["manual_sleep_cycle"]
        finally:
            await db.close()

    asyncio.run(_run())


def test_desktop_panel_proxy_blocks_forwarding_during_recovery_and_filters_spaced_set_cookie():
    proxy = PanelProxy(
        static_dir=None,
        api_url="http://127.0.0.1:18080",
        server_first=True,
        upstream_token="super-secret-admin-tok",
        require_desktop_session=False,
        initial_recovery={"code": "identity_mismatch", "title": "Mismatch", "detail": "Blocked"},
    )
    app = proxy._build_app()
    client = TestClient(app)
    r_api = client.get("/api/status")
    assert r_api.status_code == 503
    r_root = client.get("/", follow_redirects=False)
    assert r_root.status_code == 302
    assert r_root.headers["location"] == "/__desktop/recovery"

    fake_upstream = SimpleNamespace(
        status=200,
        headers=SimpleNamespace(
            items=lambda: [
                ("Set-Cookie", "bh_desktop_session = evil; Path=/"),
                ("Set-Cookie", "other_cookie=ok; Path=/"),
                ("Content-Type", "application/json"),
            ],
            getall=lambda name, default=None: [],
        ),
    )
    filtered = proxy._client_headers(fake_upstream)
    cookies = [v.decode("latin-1") for k, v in filtered if k == b"set-cookie"]
    assert cookies == ["other_cookie=ok; Path=/"]


def test_desktop_app_url_validation_hardening():
    assert is_allowed_external_url("https://mybox.tail123.ts.net/app") is True
    assert is_allowed_external_url("https://.ts.net/app") is False
    assert is_allowed_external_url("https://a..b.ts.net/app") is False
    assert is_allowed_external_url("https://mybox.tail123.ts.net/a b") is False
    ok, code, _, _ = verify_remote_hub("ftp://127.0.0.1:8080")
    assert ok is False and code == "invalid_url"


def test_probe_url_rejects_invalid_and_zero_ports_without_500():
    from botheart.web.api import _resolve_and_validate_probe_url

    for bad in ("ws://127.0.0.1:99999", "ws://127.0.0.1:0", "ws://127.0.0.1:abc"):
        ok, err, ip = _resolve_and_validate_probe_url(bad, allowed_schemes={"ws", "wss"}, allow_loopback=True)
        assert ok is False and "端口" in err and ip == ""


def test_plugin_studio_validates_positional_set_and_dynamic_aliases():
    from botheart.plugins.builtin.plugin_studio import validate_plugin_code

    fake_cmd = SimpleNamespace(name="允许", aliases=("approve",))
    fake_loader = SimpleNamespace(_plugins={"approval": SimpleNamespace(commands=(fake_cmd,), tools=())})

    code_pos = '''
from botheart.plugins.base import BotPlugin
plugin = BotPlugin(name="u_pos", description="d", version="1.0", author="a")
@plugin.command("foo", ("允许",))
async def cmd(ctx, msg, args):
    return "ok"
'''
    res1 = validate_plugin_code("u_pos", code_pos, loader=fake_loader)
    assert res1["ok"] is False and any("冲突" in e for e in res1["errors"])

    code_dyn = '''
from botheart.plugins.base import BotPlugin
plugin = BotPlugin(name="u_dyn", description="d", version="1.0", author="a")
A = ("允许",)
@plugin.command("foo", aliases=A)
async def cmd(ctx, msg, args):
    return "ok"
'''
    res2 = validate_plugin_code("u_dyn", code_dyn, loader=fake_loader)
    assert res2["ok"] is False and any("aliases" in e for e in res2["errors"])


def test_person_profile_raw_records_filters_tool_experiences(tmp_path):
    from botheart.memory.person_profile import PersonProfile

    async def _run():
        db = DB(str(tmp_path / "prof.db"))
        await db.init()
        try:
            resolver = IdentityResolver(db)
            p1 = (await resolver.resolve(Platform.QQ, "111", "Alice")).id
            ch = "qq:private:111"
            await db.execute(
                "INSERT INTO experiences(id, source_key, episode_id, actor, person_id, channel_key, content, outcome, occurred_at, invalidated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,0)",
                ("e_tool", "sk1", "ep1", "tool", p1, ch, "tool output", "", 100.0),
            )
            await db.execute(
                "INSERT INTO experiences(id, source_key, episode_id, actor, person_id, channel_key, content, outcome, occurred_at, invalidated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,0)",
                ("e_user", "sk2", "ep1", "user", p1, ch, "hello world", "", 101.0),
            )
            prof = PersonProfile(db)
            recs = await prof.raw_records(p1, ch)
            sids = [r["source_id"] for r in recs]
            assert "experience:e_user" in sids
            assert "experience:e_tool" not in sids
        finally:
            await db.close()

    asyncio.run(_run())

