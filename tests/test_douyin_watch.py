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
    await db.execute("INSERT OR IGNORE INTO persons(id,name) VALUES('p-owner','我')")
    await db.execute(
        "INSERT OR IGNORE INTO bindings(platform,external_id,person_id,is_owner) VALUES('qq','10001','p-owner',1)"
    )
    await db.execute(
        "INSERT OR IGNORE INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','10001','p-owner',1)"
    )
    await db.kv_set("qq:private:10001", "0")
    await db.kv_set("qqbot:private:10001", "0")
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


async def test_streak_empty_adapter_delivery_raises_and_does_not_mark_notified(tmp_path, monkeypatch):
    class EmptyResponseAdapter:
        def __init__(self) -> None:
            self.connected = False
            self.sent: list[tuple[str, str]] = []

        async def send(self, channel: ChatChannel, segments):
            if not self.connected:
                return SimpleNamespace(segments=[], group_msg_id="")
            text = "".join(s.data.get("text", "") for s in segments)
            self.sent.append((channel.key(), text))
            return SimpleNamespace(segments=list(segments), group_msg_id="msg-2")

    adapter = EmptyResponseAdapter()
    db = DB(tmp_path / "douyin_watch_empty.db")
    await db.init()
    await db.execute("INSERT OR IGNORE INTO persons(id,name) VALUES('p-owner','我')")
    await db.execute(
        "INSERT OR IGNORE INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','10001','p-owner',1)"
    )
    await db.kv_set("qqbot:private:10001", "0")
    ctx = PluginContext(None, db, None, FakeAdapters(adapter), None)
    monkeypatch.setattr(settings, "douyin_recovery_owner_channel", "qqbot:private:10001")
    monkeypatch.setattr(settings, "douyin_recovery_socket", "/tmp/douyin.sock")
    monkeypatch.setattr(settings, "douyin_recovery_token", "t" * 40)
    monkeypatch.setattr(settings, "douyin_streak_enabled", True)
    monkeypatch.setattr(settings, "douyin_streak_time", "09:00")

    async def fake_streak(socket_path, token, op):
        return {
            "date": "2026-12-12",
            "target": "8 个火花会话",
            "status": "sent_confirmed",
            "days": 428,
            "message": "共 8 个会话：已发「1」待回复 8",
        }

    monkeypatch.setattr(douyin_watch, "request_streak", fake_streak)
    now_ts = 1797037560.0  # 2026-12-12 09:06 CST
    try:
        await douyin_watch.poll_streak_once(ctx, now=now_ts)
        assert adapter.sent == []
        assert (await db.kv_get(douyin_watch._KV_STREAK_NOTIFIED_DATE)) is None

        adapter.connected = True
        await douyin_watch.poll_streak_once(ctx, now=now_ts + 60)
        assert len(adapter.sent) == 1
        assert (await db.kv_get(douyin_watch._KV_STREAK_NOTIFIED_DATE)) == "2026-12-12"
    finally:
        await db.close()


async def test_sustained_unavailable_heals_then_escalates_and_mirrors_to_app_on_qq_fail(tmp_path, monkeypatch):
    from botheart.core.outbound_history import list_recent_safe_plugin_events

    adapter = FakeAdapter(fail=True)
    db, ctx = await _make_ctx(tmp_path, adapter)
    monkeypatch.setattr(settings, "douyin_recovery_owner_channel", "qqbot:private:10001")
    monkeypatch.setattr(settings, "douyin_recovery_socket", "/tmp/douyin.sock")
    monkeypatch.setattr(settings, "douyin_recovery_token", "t" * 40)
    monkeypatch.setattr(settings, "douyin_streak_enabled", True)
    monkeypatch.setattr(settings, "douyin_streak_time", "09:00")

    ops: list[str] = []

    async def fake_recovery(socket_path, token, op, device_scope):
        return {"state": "unavailable"}

    async def fake_streak(socket_path, token, op):
        ops.append(op)
        return {"status": "unavailable", "message": "chrome down"}

    monkeypatch.setattr(douyin_watch, "request_recovery", fake_recovery)
    monkeypatch.setattr(douyin_watch, "request_streak", fake_streak)

    t0 = 1797037800.0  # 2026-12-12 09:10 CST
    try:
        await douyin_watch.poll_once(ctx, now=t0)
        assert ops == []  # 1st miss: no heal yet
        await douyin_watch.poll_once(ctx, now=t0 + 600)
        assert ops == ["heal_reload"]  # 2nd miss: triggers 1 safe heal
        await douyin_watch.poll_once(ctx, now=t0 + 1800)  # 30 min sustained unavailable -> alert!
        # QQ failed, so it mirrored to safe_plugin_events for Companion App!
        events = await list_recent_safe_plugin_events(db, ["qqbot:private:10001"], since_ts=t0 - 10)
        assert any("持续失联" in e["summary"] for e in events)
        assert (await db.kv_get(douyin_watch._KV_UNAVAILABLE_ALERT_DATE)) is None

        # Once QQ recovers, alert delivers to QQ and locks alert date for today.
        adapter.fail = False
        await douyin_watch.poll_once(ctx, now=t0 + 2400)
        assert len(adapter.sent) == 1
        assert "持续失联" in adapter.sent[0][1]
        assert (await db.kv_get(douyin_watch._KV_UNAVAILABLE_ALERT_DATE)) == "2026-12-12"
    finally:
        await db.close()


async def test_evening_redline_and_gray_streak_reminders_and_check_command(tmp_path, monkeypatch):
    from datetime import datetime
    from botheart.douyin_streak import SHANGHAI_TZ

    adapter = FakeAdapter()
    db, ctx = await _make_ctx(tmp_path, adapter)
    monkeypatch.setattr(settings, "douyin_recovery_owner_channel", "qqbot:private:10001")
    monkeypatch.setattr(settings, "douyin_recovery_socket", "/tmp/douyin.sock")
    monkeypatch.setattr(settings, "douyin_recovery_token", "t" * 40)
    monkeypatch.setattr(settings, "douyin_streak_enabled", True)
    monkeypatch.setattr(settings, "douyin_streak_time", "09:00")

    streak_state = {
        "date": "2026-12-12",
        "target": "8 个火花会话",
        "status": "due",
        "days": 416,
        "chat_tabs": 1,
        "due_targets": ["示例好友A(416天)"],
        "unreplied_targets": ["示例好友B(142天)"],
        "message": "8 个会话：已续 6，待续 1（示例好友A(416天)）",
    }

    async def fake_recovery(socket_path, token, op, device_scope):
        return {"state": "ready"}

    async def fake_streak(socket_path, token, op):
        return dict(streak_state)

    monkeypatch.setattr(douyin_watch, "request_recovery", fake_recovery)
    monkeypatch.setattr(douyin_watch, "request_streak", fake_streak)
    await db.kv_set(douyin_watch._KV_STREAK_NOTIFIED_DATE, "2026-12-12")

    ts_2105 = datetime(2026, 12, 12, 21, 5, 0, tzinfo=SHANGHAI_TZ).timestamp()
    ts_2135 = datetime(2026, 12, 12, 21, 35, 0, tzinfo=SHANGHAI_TZ).timestamp()
    try:
        # 21:05: due target triggers 21:00 redline emergency alert!
        await douyin_watch.poll_once(ctx, now=ts_2105)
        assert len(adapter.sent) == 1
        assert "21:00" in adapter.sent[0][1] and "示例好友A" in adapter.sent[0][1]

        # 21:35: unreplied gray target triggers 21:30 gentle reminder!
        streak_state["status"] = "sent_confirmed"
        streak_state["due_targets"] = []
        await douyin_watch.poll_once(ctx, now=ts_2135)
        assert len(adapter.sent) == 2
        assert "21:30" in adapter.sent[1][1] and "示例好友B" in adapter.sent[1][1]

        # /douyin check command outputs full diagnostic summary
        owner_msg = ChatMessage(
            platform=Platform.QQBOT,
            channel=ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="10001"),
            sender_id="10001",
            sender_name="owner",
            segments=[text_segment("/douyin check")],
        )
        ctx.msg = owner_msg
        ctx.is_owner_fn = lambda m: _true()
        await douyin_watch.cmd_douyin(ctx, owner_msg, "check")
        assert "全链路体检" in adapter.sent[-1][1]
        assert "Chrome /chat 标签页：1 个" in adapter.sent[-1][1]
    finally:
        await db.close()


async def test_douyin_confirm_recover_command_forwards_target_and_updates_ledger(tmp_path, monkeypatch):
    adapter = FakeAdapter()
    db, ctx = await _make_ctx(tmp_path, adapter)
    monkeypatch.setattr(settings, "douyin_recovery_owner_channel", "qqbot:private:10001")
    monkeypatch.setattr(settings, "douyin_recovery_socket", "/tmp/douyin.sock")
    monkeypatch.setattr(settings, "douyin_recovery_token", "t" * 40)
    monkeypatch.setattr(settings, "douyin_streak_enabled", True)

    captured: list[tuple[str, str]] = []

    async def fake_streak(socket_path, token, op, *, target=""):
        captured.append((op, target))
        return {
            "date": "2026-12-16",
            "target": "8 个火花会话",
            "status": "sent_confirmed",
            "days": 0,
            "confirmed_recover_targets": ["好友乙"],
            "message": "共 8 个会话：已发「1」待回复 1（好友乙）；原已续 7",
        }

    monkeypatch.setattr(douyin_watch, "request_streak", fake_streak)
    try:
        owner_msg = ChatMessage(
            platform=Platform.QQBOT,
            channel=ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="10001"),
            sender_id="10001",
            sender_name="owner",
            segments=[text_segment("/douyin 确认续火花 好友乙")],
        )
        ctx.msg = owner_msg
        ctx.is_owner_fn = lambda m: _true()
        await douyin_watch.cmd_douyin(ctx, owner_msg, "确认续火花 好友乙")
        assert captured == [("confirm_recover", "好友乙")]
        assert "已确认断火继续续（好友乙）" in adapter.sent[-1][1]
    finally:
        await db.close()

