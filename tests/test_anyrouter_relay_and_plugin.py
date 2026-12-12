from datetime import datetime
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from botheart.anyrouter_checkin import SHANGHAI_TZ
from botheart.anyrouter_relay import create_app
from botheart.config import settings
from botheart.core.db import DB
from botheart.identity.companion import CompanionDevices
from botheart.plugins.base import PluginContext
from botheart.plugins.builtin import anyrouter_checkin as plugin_mod
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, text_segment
from botheart.web import companion
from test_companion import companion_client, owner_headers


class FakeAdapter:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.sent: list[tuple[str, str]] = []

    async def send(self, channel: ChatChannel, segments):
        if self.fail:
            raise RuntimeError("qq send error")
        text = "".join(s.data.get("text", "") for s in segments)
        self.sent.append((channel.key(), text))
        return SimpleNamespace(segments=list(segments), group_msg_id="m-1")


class FakeAdapters:
    def __init__(self, adapter: FakeAdapter):
        self._adapter = adapter

    def get(self, platform: Platform):
        return self._adapter if platform in (Platform.QQ, Platform.QQBOT) else None


async def test_relay_enforces_token_and_fixed_operations():
    state = None
    run_args = []

    async def runner(force: bool):
        nonlocal state
        run_args.append(force)
        state = {
            "date": "2026-12-10",
            "status": "checked_in",
            "message": "签到成功",
            "quota_text": "当前余额约 $12.00",
            "checked_at": 1796880000,
            "mode": "cdp",
            "site": "https://anyrouter.top",
        }
        return state

    token = "a" * 40
    headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}

    async def inspector():
        return {"state": "login_required", "message": "未登录", "quota_text": ""}

    async def pw_login(user: str, pw: str):
        assert user == "alice" and pw == "pw123"
        return {"state": "ready", "message": "登录成功", "quota_text": "当前余额约 $12.00"}

    app = create_app(token, runner, lambda: state, inspector=inspector, password_login=pw_login)
    async with TestClient(TestServer(app)) as client:
        assert (await client.post("/anyrouter/checkin", json={"op": "status"})).status == 401
        assert (await client.post("/anyrouter/checkin", json={"op": "shell"}, headers=headers)).status == 400
        assert (await client.post("/anyrouter/checkin?x=1", json={"op": "status"}, headers=headers)).status == 400

        async with client.post("/anyrouter/checkin", json={"op": "status"}, headers=headers) as resp:
            assert resp.status == 200
            assert resp.headers["Cache-Control"] == "no-store"
            assert (await resp.json())["status"] == "idle"

        async with client.post("/anyrouter/checkin", json={"op": "run"}, headers=headers) as resp:
            assert resp.status == 200
            body = await resp.json()
            assert body["status"] == "checked_in"
            assert "$12.00" in body["quota_text"]
        assert run_args == [False]

        async with client.post("/anyrouter/checkin", json={"op": "force"}, headers=headers) as resp:
            assert resp.status == 200
        assert run_args == [False, True]

        # Recovery endpoint checks auth, status, password login, and check-in
        assert (await client.post("/anyrouter/recovery", json={"op": "status"})).status == 401
        assert (await client.post("/anyrouter/recovery", json={"op": "login", "username": "", "password": "x"}, headers=headers)).status == 400
        async with client.post("/anyrouter/recovery", json={"op": "status"}, headers=headers) as resp:
            assert resp.status == 200
            assert (await resp.json())["state"] == "login_required"
        async with client.post("/anyrouter/recovery", json={"op": "login", "username": "alice", "password": "pw123"}, headers=headers) as resp:
            assert resp.status == 200
            assert (await resp.json())["state"] == "ready"
        async with client.post("/anyrouter/recovery", json={"op": "checkin"}, headers=headers) as resp:
            assert resp.status == 200
            assert (await resp.json())["state"] == "checked_in"


async def test_anyrouter_relay_login_brute_force_cooldown():
    clock = [100.0]
    attempts = 0

    async def runner(force: bool):
        return {"status": "idle"}

    async def bad_login(user: str, pw: str):
        nonlocal attempts
        attempts += 1
        return {"state": "invalid_credentials", "message": "密码错误"}

    token = "d" * 40
    headers = {"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}
    app = create_app(
        token, runner, lambda: None,
        password_login=bad_login, monotonic=lambda: clock[0],
        max_login_failures=3, login_cooldown_s=60.0,
    )
    async with TestClient(TestServer(app)) as client:
        for _ in range(3):
            async with client.post("/anyrouter/recovery", json={"op": "login", "username": "u", "password": "bad"}, headers=headers) as r:
                assert (await r.json())["state"] == "invalid_credentials"
        assert attempts == 3
        # 4th attempt during cooldown is rejected without calling browser login.
        async with client.post("/anyrouter/recovery", json={"op": "login", "username": "u", "password": "bad"}, headers=headers) as r:
            body = await r.json()
            assert body["state"] == "unavailable"
            assert "过多" in body["message"]
        assert attempts == 3
        # After cooldown elapses, attempts resume.
        clock[0] = 161.0
        async with client.post("/anyrouter/recovery", json={"op": "login", "username": "u", "password": "bad"}, headers=headers) as r:
            assert (await r.json())["state"] == "invalid_credentials"
        assert attempts == 4


async def test_plugin_notifies_problem_once_then_notifies_success_and_dedups_day(tmp_path, monkeypatch):
    adapter = FakeAdapter()
    db = DB(tmp_path / "anyrouter.db")
    await db.init()
    await db.execute("INSERT OR IGNORE INTO persons(id,name) VALUES('p-owner','我')")
    await db.execute(
        "INSERT OR IGNORE INTO bindings(platform,external_id,person_id,is_owner) VALUES('qq','10001','p-owner',1)"
    )
    await db.kv_set("qq:private:10001", "0")
    ctx = PluginContext(None, db, None, FakeAdapters(adapter), None)

    monkeypatch.setattr(settings, "anyrouter_owner_channel", "qq:private:10001")
    monkeypatch.setattr(settings, "anyrouter_relay_socket", "/tmp/anyrouter.sock")
    monkeypatch.setattr(settings, "anyrouter_relay_token", "b" * 40)
    monkeypatch.setattr(settings, "anyrouter_checkin_time", "08:30")

    before_due = datetime(2026, 12, 10, 8, 15, tzinfo=SHANGHAI_TZ).timestamp()
    after_due = datetime(2026, 12, 10, 8, 45, tzinfo=SHANGHAI_TZ).timestamp()
    next_day = datetime(2026, 12, 11, 8, 45, tzinfo=SHANGHAI_TZ).timestamp()

    responses = [
        {"date": "2026-12-10", "status": "login_required", "message": "会话过期"},
        {"date": "2026-12-10", "status": "login_required", "message": "会话过期"},
        {"date": "2026-12-10", "status": "checked_in", "message": "签到成功", "quota_text": "当前余额约 $20.00"},
        {"date": "2026-12-11", "status": "already_checked_in", "message": "今日已签到", "quota_text": "当前余额约 $22.00"},
    ]

    async def fake_request(socket_path, token, op="status"):
        assert op == "run"
        return responses.pop(0)

    monkeypatch.setattr(plugin_mod, "request_anyrouter", fake_request)
    try:
        # Before scheduled time -> waits silently.
        assert (await plugin_mod.poll_once(ctx, now=before_due))["status"] == "waiting"
        assert adapter.sent == []

        # Problem -> notifies QQ once.
        assert (await plugin_mod.poll_once(ctx, now=after_due))["status"] == "login_required"
        assert len(adapter.sent) == 1
        assert "重新登录" in adapter.sent[0][1]

        # Same problem on next poll -> deduped.
        assert (await plugin_mod.poll_once(ctx, now=after_due + 900))["status"] == "login_required"
        assert len(adapter.sent) == 1

        # After user re-logs in -> succeeds and sends success notice.
        assert (await plugin_mod.poll_once(ctx, now=after_due + 1800))["status"] == "checked_in"
        assert len(adapter.sent) == 2
        assert "签到成功" in adapter.sent[1][1]
        assert "$20.00" in adapter.sent[1][1]

        # Same day after success -> no more relay calls or QQ notices.
        assert (await plugin_mod.poll_once(ctx, now=after_due + 3600))["status"] == "already_notified"
        assert len(adapter.sent) == 2

        # Next day -> triggers again and notifies.
        assert (await plugin_mod.poll_once(ctx, now=next_day))["status"] == "already_checked_in"
        assert len(adapter.sent) == 3
        assert "今日已签到" in adapter.sent[2][1]
    finally:
        await db.close()


async def test_anyrouter_command_is_owner_private_only(tmp_path, monkeypatch):
    adapter = FakeAdapter()
    db = DB(tmp_path / "anyrouter_cmd.db")
    await db.init()
    ctx = PluginContext(None, db, None, FakeAdapters(adapter), None)

    monkeypatch.setattr(settings, "anyrouter_owner_channel", "qq:private:10001")
    monkeypatch.setattr(settings, "anyrouter_relay_socket", "/tmp/anyrouter.sock")
    monkeypatch.setattr(settings, "anyrouter_relay_token", "c" * 40)

    ops = []

    async def fake_request(socket_path, token, op="status"):
        ops.append(op)
        return {"date": "2026-12-10", "status": "checked_in", "message": "签到成功", "quota_text": "当前余额约 $10.00"}

    monkeypatch.setattr(plugin_mod, "request_anyrouter", fake_request)

    async def _is_owner(_):
        return True

    ctx.is_owner_fn = _is_owner
    try:
        stranger = ChatMessage(
            platform=Platform.QQ,
            channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="20002"),
            sender_id="20002",
            sender_name="other",
            segments=[text_segment("/anyrouter")],
        )
        ctx.msg = stranger
        await plugin_mod.cmd_anyrouter(ctx, stranger, "")
        assert adapter.sent == []

        owner = ChatMessage(
            platform=Platform.QQ,
            channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
            sender_id="10001",
            sender_name="owner",
            segments=[text_segment("/anyrouter run")],
        )
        ctx.msg = owner
        await plugin_mod.cmd_anyrouter(ctx, owner, "run")
        assert ops == ["run"]
        assert len(adapter.sent) == 1
        assert "签到成功" in adapter.sent[0][1]
    finally:
        await db.close()


async def test_companion_anyrouter_recovery_auth_validation_and_revocation(tmp_path, monkeypatch):
    db = DB(tmp_path / "companion_anyrouter.db")
    await db.init()
    calls = []
    revoke_on_next = False
    devices = CompanionDevices(db)
    owner_hdrs = None

    async def fake_relay(socket, token, payload):
        calls.append(payload)
        if revoke_on_next and owner_hdrs is not None:
            await devices.revoke(owner_hdrs["Authorization"].split()[1])
        op = payload.get("op")
        if op == "status":
            return {"state": "login_required", "message": "需要重新登录", "quota_text": ""}
        if op == "login":
            return {"state": "ready", "message": "登录成功", "quota_text": "当前余额约 $10.00"}
        if op == "checkin":
            return {"state": "checked_in", "message": "签到成功", "quota_text": "当前余额约 $12.00"}
        return {"state": "unavailable"}

    monkeypatch.setattr(companion, "request_anyrouter_recovery", fake_relay)
    monkeypatch.setattr(settings, "anyrouter_owner_channel", "")
    try:
        owner_hdrs = await owner_headers(db, "owner")
        other_hdrs = await owner_headers(db, "other")
        async with companion_client(db, None) as client:
            route = "/companion/v1/anyrouter/recovery"
            # Unauthenticated -> 401
            assert (await client.get(route)).status_code == 401
            assert (await client.post(route + "/checkin")).status_code == 401
            assert (await client.post(route + "/login", json={"username": "u", "password": "p"})).status_code == 401

            # Unconfigured owner channel -> 404
            assert (await client.get(route, headers=owner_hdrs)).status_code == 404

            monkeypatch.setattr(settings, "anyrouter_owner_channel", "qqbot:private:owner")
            # Other owner -> 403
            assert (await client.get(route, headers=other_hdrs)).status_code == 403
            assert (await client.post(route + "/checkin", headers=other_hdrs)).status_code == 403
            assert (
                await client.post(route + "/login", headers=other_hdrs, json={"username": "u", "password": "p"})
            ).status_code == 403

            # Owner GET status -> 200 + no-store
            resp = await client.get(route, headers=owner_hdrs)
            assert resp.status_code == 200
            assert resp.headers["Cache-Control"] == "no-store"
            assert resp.json()["state"] == "login_required"

            # Owner POST login validation -> 400 on blank/bad payload
            assert (await client.post(route + "/login", headers=owner_hdrs, json={"username": "  ", "password": "p"})).status_code == 400
            assert (await client.post(route + "/login", headers=owner_hdrs, json={"username": "u", "password": ""})).status_code == 400

            # Owner POST login -> 200 + trimmed username
            resp = await client.post(route + "/login", headers=owner_hdrs, json={"username": " alice ", "password": "secret"})
            assert resp.status_code == 200
            assert resp.headers["Cache-Control"] == "no-store"
            assert resp.json()["state"] == "ready"

            # Owner POST checkin -> 200
            resp = await client.post(route + "/checkin", headers=owner_hdrs)
            assert resp.status_code == 200
            assert resp.headers["Cache-Control"] == "no-store"
            assert resp.json()["state"] == "checked_in"

            # Revoked mid-flight -> 401
            revoke_on_next = True
            assert (await client.get(route, headers=owner_hdrs)).status_code == 401
            assert (await client.get(route, headers=owner_hdrs)).status_code == 401

        assert calls == [
            {"op": "status"},
            {"op": "login", "username": "alice", "password": "secret"},
            {"op": "checkin"},
            {"op": "status"},
        ]
    finally:
        await db.close()
