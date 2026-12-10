from types import SimpleNamespace

from botheart.config import settings
from botheart.core.db import DB
from botheart.plugins.base import PluginContext
from botheart.plugins.builtin import douyin_watch
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, text_segment


class FakeAdapter:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.sent: list[tuple[str, str]] = []

    async def send(self, channel: ChatChannel, segments):
        if self.fail:
            raise RuntimeError("send failed")
        text = "".join(s.data.get("text", "") for s in segments)
        self.sent.append((channel.key(), text))
        return SimpleNamespace(segments=list(segments), group_msg_id="msg-1")


class FakeAdapters:
    def __init__(self, adapter: FakeAdapter):
        self._adapter = adapter

    def get(self, platform: Platform):
        return self._adapter if platform in (Platform.QQ, Platform.QQBOT) else None


async def _make_ctx(tmp_path, adapter: FakeAdapter):
    db = DB(tmp_path / "douyin_watch.db")
    await db.init()
    ctx = PluginContext(None, db, None, FakeAdapters(adapter), None)
    return db, ctx


async def test_unavailable_never_alerts_and_login_required_dedups_then_recovers(tmp_path, monkeypatch):
    adapter = FakeAdapter()
    db, ctx = await _make_ctx(tmp_path, adapter)
    calls = []
    states = ["unavailable", "login_required", "login_required", "unavailable", "ready", "ready"]

    async def fake_request(socket_path, token, op, device_scope):
        calls.append(op)
        return {"state": states.pop(0)}

    monkeypatch.setattr(douyin_watch, "request_recovery", fake_request)
    monkeypatch.setattr(settings, "douyin_recovery_owner_channel", "qq:private:10001")
    monkeypatch.setattr(settings, "douyin_recovery_socket", "/tmp/douyin.sock")
    monkeypatch.setattr(settings, "douyin_recovery_token", "t" * 40)
    try:
        # 1. Network unavailable -> zero alerts
        assert await douyin_watch.poll_once(ctx) == "unavailable"
        assert adapter.sent == []

        # 2. Confirmed sign-out -> one QQ alert
        assert await douyin_watch.poll_once(ctx) == "login_required"
        assert len(adapter.sent) == 1
        assert adapter.sent[0][0] == "qq:private:10001"
        assert "掉线" in adapter.sent[0][1]

        # 3. Repeated sign-out -> deduped, no spam
        assert await douyin_watch.poll_once(ctx) == "login_required"
        assert len(adapter.sent) == 1

        # 4. Transient network blip during outage -> still silent, preserves outage state
        assert await douyin_watch.poll_once(ctx) == "unavailable"
        assert len(adapter.sent) == 1

        # 5. Restored ready -> sends one recovery notice
        assert await douyin_watch.poll_once(ctx) == "ready"
        assert len(adapter.sent) == 2
        assert "恢复" in adapter.sent[1][1]

        # 6. Subsequent ready -> silent
        assert await douyin_watch.poll_once(ctx) == "ready"
        assert len(adapter.sent) == 2

        # Must only ever issue read-only 'status' op
        assert calls == ["status"] * 6
    finally:
        await db.close()


async def test_failed_delivery_retries_on_next_poll_and_mismatch_alerts(tmp_path, monkeypatch):
    adapter = FakeAdapter(fail=True)
    db, ctx = await _make_ctx(tmp_path, adapter)

    async def fake_request(socket_path, token, op, device_scope):
        return {"state": "account_mismatch"}

    monkeypatch.setattr(douyin_watch, "request_recovery", fake_request)
    monkeypatch.setattr(settings, "douyin_recovery_owner_channel", "qq:private:10001")
    monkeypatch.setattr(settings, "douyin_recovery_socket", "/tmp/douyin.sock")
    monkeypatch.setattr(settings, "douyin_recovery_token", "t" * 40)
    try:
        assert await douyin_watch.poll_once(ctx) == "account_mismatch"
        assert adapter.sent == []
        # Next poll succeeds when adapter recovers.
        adapter.fail = False
        assert await douyin_watch.poll_once(ctx) == "account_mismatch"
        assert len(adapter.sent) == 1
        assert "不符" in adapter.sent[0][1]
    finally:
        await db.close()


async def test_douyin_command_enforces_owner_private_channel(tmp_path, monkeypatch):
    adapter = FakeAdapter()
    db, ctx = await _make_ctx(tmp_path, adapter)
    monkeypatch.setattr(settings, "douyin_recovery_owner_channel", "qq:private:10001")
    monkeypatch.setattr(settings, "douyin_recovery_socket", "/tmp/douyin.sock")
    monkeypatch.setattr(settings, "douyin_recovery_token", "t" * 40)

    async def fake_request(socket_path, token, op, device_scope):
        return {"state": "ready"}

    monkeypatch.setattr(douyin_watch, "request_recovery", fake_request)
    try:
        group_msg = ChatMessage(
            platform=Platform.QQ,
            channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id="999"),
            sender_id="10001",
            sender_name="owner",
            segments=[text_segment("/douyin")],
        )
        ctx.msg = group_msg
        ctx.is_owner_fn = lambda m: _true()
        await douyin_watch.cmd_douyin(ctx, group_msg, "")
        assert adapter.sent == []

        owner_msg = ChatMessage(
            platform=Platform.QQ,
            channel=ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="10001"),
            sender_id="10001",
            sender_name="owner",
            segments=[text_segment("/douyin")],
        )
        ctx.msg = owner_msg
        await douyin_watch.cmd_douyin(ctx, owner_msg, "")
        assert len(adapter.sent) == 1
        assert "已登录" in adapter.sent[0][1]
    finally:
        await db.close()


async def _true():
    return True
