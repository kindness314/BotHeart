"""Regression tests for cloud-patch absorption, QQBot hardening, parallel vision, and fresh reading cue."""
from __future__ import annotations

import asyncio
import time
from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest

from botheart.adapters.qqbot.adapter import QQBotAdapter
from botheart.adapters.qqbot.client import QQBotClient, QQBotError
from botheart.agent.reading.service import ReadingService
from botheart.config import settings
from botheart.core import chat_attachments, clock
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.guardrails import GuardrailBlocked
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform
from botheart.usage_requests import usage_request_reply, validate_custom_period
from botheart.ysu import queries


@pytest.mark.asyncio
async def test_db_creates_usage_report_request_tables_and_queues_request(tmp_path):
    db = DB(str(tmp_path / "botheart.db"))
    await db.init()
    try:
        tables = {
            row["name"]
            for row in await db.query("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {
            "usage_report_request_grants",
            "usage_report_requests",
            "usage_report_request_devices",
        } <= tables

        # Seed owner binding, paired companion device, allowed channel, and grant
        person_id = "p-owner"
        channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="u-1")
        await db.kv_set(channel.key(), "0")
        await db.execute(
            "INSERT INTO bindings(platform, external_id, person_id, is_owner) VALUES(?,?,?,1)",
            ("qqbot", "u-1", person_id),
        )
        await db.execute(
            "INSERT INTO bindings(platform, external_id, person_id, is_owner) VALUES(?,?,?,0)",
            ("companion", "dev-chan-1", person_id),
        )
        now = time.time()
        await db.execute(
            "INSERT INTO companion_devices(id, person_id, platform, account, channel_id, label, token_hash, created_at, last_seen_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("dev-1", person_id, "qqbot", "u-1", "dev-chan-1", "Pixel", "h", now, now),
        )
        await db.execute("INSERT INTO usage_report_request_grants(device_id) VALUES(?)", ("dev-1",))

        msg = ChatMessage(
            platform=Platform.QQBOT,
            channel=channel,
            sender_id="u-1",
            sender_name="Owner",
            raw_text="帮我总结最近7天用机情况",
            msg_id="m-usage-1",
        )
        reply = await usage_request_reply(db, msg, person_id)
        assert reply is not None
        assert "已受理" in reply

        rows = await db.query("SELECT * FROM usage_report_requests")
        assert len(rows) == 1
        assert rows[0]["source_id"] == "m-usage-1"
    finally:
        await db.close()


def test_validate_custom_period_bounds():
    today = clock.now_local().date()
    validate_custom_period(today - timedelta(days=6), today)
    with pytest.raises(ValueError):
        validate_custom_period(today, today + timedelta(days=1))
    with pytest.raises(ValueError):
        validate_custom_period(today - timedelta(days=60), today)


def test_ysu_go_catalog_parse():
    q = queries.parse("go gpa")
    assert q.action == "go"
    assert q.code == "gpa"
    assert q.options == ()
    assert q.page == 1

    q2 = queries.parse("go grade-search 物理 2")
    assert q2.code == "grade-search"
    assert q2.options == ("物理", "")
    assert q2.page == 2


@pytest.mark.asyncio
async def test_qqbot_client_retries_once_on_401():
    calls: list[tuple[str, str]] = []

    class _FakeResp:
        def __init__(self, status: int, text: str):
            self.status = status
            self._text = text

        async def text(self):
            return self._text

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeSession:
        closed = False

        def request(self, method, url, **kwargs):
            auth_hdr = (kwargs.get("headers") or {}).get("Authorization", "")
            calls.append((url, auth_hdr))
            if url.endswith("/app/getAppAccessToken"):
                n = sum(1 for u, _ in calls if u.endswith("/app/getAppAccessToken"))
                return _FakeResp(200, f'{{"access_token":"tok-{n}","expires_in":"7200"}}')
            if auth_hdr == "QQBot tok-1":
                return _FakeResp(401, '{"message":"token expired"}')
            return _FakeResp(200, '{"url":"wss://example.invalid"}')

    client = QQBotClient(app_id="a", app_secret="s", api_base="https://api.example.invalid", session=_FakeSession())
    url = await client.gateway_url()
    assert url == "wss://example.invalid"
    assert [hdr for _, hdr in calls if hdr] == ["QQBot tok-1", "QQBot tok-2"]


@pytest.mark.asyncio
async def test_qqbot_client_does_not_loop_forever_on_persistent_401():
    class _FakeResp:
        def __init__(self, status: int, text: str):
            self.status = status
            self._text = text

        async def text(self):
            return self._text

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    api_hits = 0

    class _FakeSession:
        closed = False

        def request(self, method, url, **kwargs):
            nonlocal api_hits
            if url.endswith("/app/getAppAccessToken"):
                return _FakeResp(200, '{"access_token":"bad-tok","expires_in":"7200"}')
            api_hits += 1
            return _FakeResp(401, '{"message":"unauthorized"}')

    client = QQBotClient(app_id="a", app_secret="s", api_base="https://api.example.invalid", session=_FakeSession())
    with pytest.raises(QQBotError) as exc_info:
        await client.gateway_url()
    assert exc_info.value.status == 401
    assert api_hits == 2


@pytest.mark.asyncio
async def test_qqbot_adapter_deduplicates_replayed_inbound_msg_id():
    bus = EventBus()
    adapter = QQBotAdapter(bus)
    dispatched: list[str] = []
    adapter._dispatch = AsyncMock(side_effect=lambda msg: dispatched.append(msg.msg_id))

    ch = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="user-1")
    payload = {"id": "dup-msg-1", "content": "你好", "_received_at": 1000.0}
    await adapter._dispatch_inbound(ch, payload, sender_id="user-1", sender_name="U", mentioned=False)
    await adapter._dispatch_inbound(ch, payload, sender_id="user-1", sender_name="U", mentioned=False)
    await adapter._dispatch_inbound(
        ch, {"id": "dup-msg-2", "content": "第二条", "_received_at": 1001.0},
        sender_id="user-1", sender_name="U", mentioned=False,
    )
    assert dispatched == ["dup-msg-1", "dup-msg-2"]


@pytest.mark.asyncio
async def test_chat_attachments_parallel_visuals_preserve_order_and_propagate_guardrail(monkeypatch):
    in_flight = 0
    max_in_flight = 0

    async def fake_describe(data: bytes, *, ocr_when_blocked: bool = False):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.03)
        in_flight -= 1
        return f"desc:{data.decode()}", ""

    monkeypatch.setattr(chat_attachments, "_describe_visual", fake_describe)
    ext = chat_attachments._Extraction()
    for i in range(4):
        ext.visual(f"第{i + 1}页", lambda n=i: f"p{n}".encode())
    rendered = await ext.render()
    assert max_in_flight >= 2
    assert rendered.index("desc:p0") < rendered.index("desc:p1") < rendered.index("desc:p2") < rendered.index("desc:p3")

    async def blocked_describe(data: bytes, *, ocr_when_blocked: bool = False):
        raise GuardrailBlocked("paused")

    monkeypatch.setattr(chat_attachments, "_describe_visual", blocked_describe)
    ext2 = chat_attachments._Extraction()
    ext2.visual("第1页", lambda: b"a")
    ext2.visual("第2页", lambda: b"b")
    with pytest.raises(GuardrailBlocked):
        await ext2.render()


@pytest.mark.asyncio
async def test_fresh_reflection_cue_surfaces_once_per_channel(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "reading_enabled", True)
    db = DB(str(tmp_path / "botheart.db"))
    await db.init()
    try:
        svc = ReadingService(db, llm=None)
        ref = await svc.store.create_reflection(topic="道德书简", question="关于时间", context="ctx")
        ref = await svc.store.save_reflection_answer(
            ref["id"], answer="真正的浪费是不曾留意当下。", answer_kind="answer", model="m"
        )
        rid, cue = await svc.fresh_reflection_cue("qqbot:private:u1")
        assert rid == ref["id"]
        assert "道德书简" in cue
        assert "留意当下" in cue

        await svc.mark_reflection_surfaced("qqbot:private:u1", rid)
        rid2, cue2 = await svc.fresh_reflection_cue("qqbot:private:u1")
        assert (rid2, cue2) == ("", "")

        # Another private channel can still receive it once
        rid3, cue3 = await svc.fresh_reflection_cue("companion:private:u2")
        assert rid3 == ref["id"]
    finally:
        await db.close()
