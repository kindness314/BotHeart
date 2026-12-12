"""Batch B regression tests: brain reliability & security/privacy hardening."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from botheart.agent.dispatcher import ChannelDispatcher, _can_coalesce, _merge_burst
from botheart.agent.reading.service import ReadingService
from botheart.agent.reading.store import ReadingStore
from botheart.config import settings
from botheart.core.db import DB
from botheart.memory.consolidate import MemoryConsolidator
from botheart.memory.experience import redact_secrets
from botheart.memory.store import MemoryStore
from botheart.memory.vector import VectorStore
from botheart.plugins.base import PluginContext
from botheart.plugins.builtin import github_read
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, Segment, SegmentType, text_segment
from botheart.web.companion import _attachment_blob_path, _write_attachment_blob, sweep_orphan_attachment_blobs


def _private_msg(text: str, *, segments=None, msg_id: str = "m1") -> ChatMessage:
    ch = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner1")
    return ChatMessage(
        platform=Platform.QQBOT,
        channel=ch,
        sender_id="owner1",
        sender_name="owner",
        msg_id=msg_id,
        segments=segments if segments is not None else [text_segment(text)],
        raw_text=text,
    )


def test_dispatcher_does_not_coalesce_forwarded_records_or_attachment_context_and_caps_length(monkeypatch):
    fwd = _private_msg("[好友的聊天记录]\n=== 消息 1 ===\n你好")
    assert _can_coalesce(fwd) is False

    img_ctx = _private_msg(
        "看这个",
        segments=[Segment(type=SegmentType.TEXT, data={"text": "看这个", "attachment_context": "[图片] 截图"})],
    )
    assert _can_coalesce(img_ctx) is False

    monkeypatch.setattr(settings, "max_message_chars", 300)
    m1 = _private_msg("a" * 200, msg_id="1")
    m2 = _private_msg("b" * 200, msg_id="2")
    merged = _merge_burst([m1, m2])
    assert len(merged.raw_text) <= 300


@pytest.mark.asyncio
async def test_dispatcher_burst_never_drops_message_across_window():
    received: list[str] = []

    async def handle(msg: ChatMessage) -> None:
        received.append(msg.raw_text)

    disp = ChannelDispatcher(handle, concurrency=2, capacity=16, coalesce_s=0.03)
    try:
        for i in range(6):
            await disp.submit(_private_msg(f"msg-{i}", msg_id=f"id-{i}"))
            await asyncio.sleep(0.015)
        await asyncio.sleep(0.15)
        joined = "\n".join(received)
        for i in range(6):
            assert f"msg-{i}" in joined
    finally:
        await disp.stop()


@pytest.mark.asyncio
async def test_consolidate_keeps_unconsolidated_on_transient_llm_error(tmp_path):
    db = DB(tmp_path / "cons.db")
    await db.init()
    try:
        ch = "qqbot:private:u1"
        await db.kv_set(ch, "0")
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, ts, consolidated_at)"
            " VALUES ('m1', ?, 'user', '我下周五要参加架构答辩，有点紧张', 'u1', 'u1', ?, 0)",
            (ch, time.time()),
        )

        class FlakyLLM:
            mock = False
            model = "fake-model"

            def __init__(self) -> None:
                self.calls = 0

            async def chat(self, *args, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    raise httpx.ReadTimeout("timeout")
                return '[{"subject":"答辩","content":"用户下周五有架构答辩","importance":0.8}]'

        llm = FlakyLLM()
        store = MemoryStore(db, VectorStore("t", "http://127.0.0.1:1", lambda texts: None))
        cons = MemoryConsolidator(db, store, llm)

        await cons.run_consolidation()
        row1 = await db.query_one("SELECT consolidated_at FROM messages WHERE id='m1'")
        assert row1["consolidated_at"] == 0

        await cons.run_consolidation()
        row2 = await db.query_one("SELECT consolidated_at FROM messages WHERE id='m1'")
        assert row2["consolidated_at"] > 0
        assert llm.calls == 2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_reading_dedup_beyond_100_and_negated_stance_parsing(tmp_path):
    db = DB(tmp_path / "reading.db")
    await db.init()
    try:
        store = ReadingStore(db)
        first = await store.create_reflection(topic="首题", question="unique-question-0", context="ctx")
        for i in range(1, 108):
            await store.create_reflection(topic=f"题{i}", question=f"unique-question-{i}", context="ctx")
        # list_reflections(limit=200) is capped at 100 and misses first, but find_reflection_by_question finds it!
        assert len(await store.list_reflections(limit=200)) == 100
        found = await store.find_reflection_by_question("unique-question-0")
        assert found is not None and found["id"] == first["id"]

        class StubLLM:
            async def chat(self, *args, **kwargs):
                return "This answer is not firm, it is open."

        svc = ReadingService(db, llm=StubLLM())
        assert await svc._judge_stance("我还没想清楚") == "open"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_github_read_strips_owner_token_for_group_and_buckets_cache(tmp_path, monkeypatch):
    github_read._GITHUB_CACHE.clear()
    monkeypatch.setattr(github_read, "_resolve_github_token", lambda: "github_pat_secret_12345678901234567890")
    seen_auth_headers: list[str | None] = []

    class FakeResp:
        status_code = 200
        reason_phrase = "OK"
        headers: dict[str, str] = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aiter_bytes(self):
            yield json.dumps({"full_name": "octo/demo", "description": "demo"}).encode()

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, headers=None):
            seen_auth_headers.append((headers or {}).get("Authorization"))
            return FakeResp()

    monkeypatch.setattr(github_read.httpx, "AsyncClient", FakeClient)

    db = DB(tmp_path / "gh.db")
    await db.init()
    try:
        ctx = PluginContext(None, db, None, None, None)
        # 1. Owner in private chat -> attaches Bearer token
        ctx.msg = _private_msg("check repo")
        ctx.is_owner_fn = AsyncMock(return_value=True)
        await github_read._lookup(ctx, "octo", "demo", release=False)
        assert seen_auth_headers == ["Bearer github_pat_secret_12345678901234567890"]

        # 2. Group chat -> MUST NOT attach token and MUST NOT reuse owner's authenticated cache!
        grp_ch = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.GROUP, channel_id="g1")
        ctx.msg = ChatMessage(
            platform=Platform.QQBOT, channel=grp_ch, sender_id="stranger", sender_name="s",
            segments=[text_segment("check repo")], raw_text="check repo",
        )
        ctx.is_owner_fn = AsyncMock(return_value=False)
        await github_read._lookup(ctx, "octo", "demo", release=False)
        assert seen_auth_headers == ["Bearer github_pat_secret_12345678901234567890", None]
    finally:
        github_read._GITHUB_CACHE.clear()
        await db.close()


def test_redact_secrets_covers_github_companion_qqbot_and_jwt():
    samples = [
        "tok=github_pat_11ABCDEFG0123456789_abcdefghijklmnop",
        "ghp_1234567890abcdefghij1234567890",
        "bhd_abcdefghijklmnopqrstuvwxyz01234567890ABCD",
        "bhp_abcdefghijklmnopqrstuvwxyz012345",
        "Authorization: QQBot secret-qq-token-12345",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature_payload_here",
    ]
    for s in samples:
        out = redact_secrets(s)
        assert "11ABCDEFG" not in out
        assert "1234567890abcdefghij" not in out
        assert "abcdefghijklmnopqrstuvwxyz01234567890" not in out
        assert "secret-qq-token" not in out
        assert "signature_payload_here" not in out


@pytest.mark.asyncio
async def test_sweep_orphan_attachment_blobs_removes_only_unreferenced_bins(tmp_path):
    db = DB(tmp_path / "sweep.db")
    await db.init()
    try:
        live_id = "a" * 32
        orphan_id = "b" * 32
        _write_attachment_blob(db, live_id, b"live-bytes")
        _write_attachment_blob(db, orphan_id, b"orphan-bytes")
        await db.execute(
            "INSERT INTO companion_attachments(id, channel_key, name, mime, byte_count, body, created_at)"
            " VALUES (?, 'companion:private:c1', 'a.png', 'image/png', 10, ?, ?)",
            (live_id, b"", time.time()),
        )
        swept = await sweep_orphan_attachment_blobs(db)
        assert swept == 1
        assert _attachment_blob_path(db, live_id).is_file()
        assert not _attachment_blob_path(db, orphan_id).exists()
    finally:
        await db.close()
