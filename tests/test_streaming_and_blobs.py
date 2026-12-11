"""Tests for disk-offloaded companion attachment blobs and /api/chat/stream NDJSON streaming."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from botheart.core.db import DB
from botheart.guardrails import GuardrailBlocked
from botheart.identity.companion import CompanionDevices
from botheart.schemas.message import Platform
from botheart.web.api import WebDeps, create_api_router
from botheart.web.companion import companion_router


async def _make_paired_companion(tmp_path: Path):
    from botheart.identity.resolver import IdentityResolver

    db = DB(str(tmp_path / "botheart.db"))
    await db.init()
    person = await IdentityResolver(db).resolve(Platform.QQBOT, "u1", "Owner")
    await db.execute(
        "UPDATE bindings SET is_owner=1 WHERE platform=? AND external_id=? AND person_id=?",
        ("qqbot", "u1", person.id),
    )
    devices = CompanionDevices(db)
    code = await devices.issue("qqbot", "u1")
    token = await devices.redeem(code, label="TestPhone")
    return db, token


@pytest.mark.asyncio
async def test_companion_attachments_stored_on_disk_and_legacy_sqlite_still_readable(tmp_path):
    db, token = await _make_paired_companion(tmp_path)
    try:
        app = FastAPI()
        app.include_router(companion_router(db, orchestrator=SimpleNamespace()))
        headers = {"Authorization": f"Bearer {token}"}
        raw_bytes = b"hello companion attachment payload 12345"

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # 1. Upload -> stored on disk, SQLite body column stays empty
            up = await client.post(
                "/companion/v1/attachments",
                headers=headers,
                json={"name": "note.txt", "mime": "text/plain", "data": base64.b64encode(raw_bytes).decode()},
            )
            assert up.status_code == 200
            att_id = up.json()["id"]

            blob_file = tmp_path / "companion_attachments" / f"{att_id}.bin"
            assert blob_file.is_file()
            assert blob_file.read_bytes() == raw_bytes

            row = await db.query_one("SELECT body, byte_count FROM companion_attachments WHERE id=?", (att_id,))
            assert row["body"] == b""
            assert row["byte_count"] == len(raw_bytes)

            # 2. Download returns exact bytes from disk
            dl = await client.get(f"/companion/v1/attachments/{att_id}", headers=headers)
            assert dl.status_code == 200
            assert base64.b64decode(dl.json()["data"]) == raw_bytes

            # 3. Delete removes both DB row and disk file
            rm = await client.delete(f"/companion/v1/attachments/{att_id}", headers=headers)
            assert rm.status_code == 204
            assert not blob_file.exists()

            # 4. Legacy row whose bytes live in SQLite body column still downloads cleanly
            legacy_id = uuid4().hex
            device = await CompanionDevices(db).authenticate(token)
            channel_key = f"companion:private:{device['channel_id']}"
            legacy_bytes = b"legacy sqlite blob"
            await db.execute(
                "INSERT INTO companion_attachments(id,channel_key,name,mime,body,byte_count,created_at) VALUES(?,?,?,?,?,?,?)",
                (legacy_id, channel_key, "old.txt", "text/plain", legacy_bytes, len(legacy_bytes), time.time()),
            )
            dl_legacy = await client.get(f"/companion/v1/attachments/{legacy_id}", headers=headers)
            assert dl_legacy.status_code == 200
            assert base64.b64decode(dl_legacy.json()["data"]) == legacy_bytes
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_companion_chat_processes_multiple_attachments_in_parallel_preserving_order(tmp_path, monkeypatch):
    from botheart.core import chat_attachments

    db, token = await _make_paired_companion(tmp_path)
    in_flight = 0
    max_in_flight = 0
    captured_attachments = []

    async def fake_describe(name: str, mime: str, data: bytes) -> str:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.03)
        in_flight -= 1
        return f"ctx:{name}:{data.decode()}"

    async def fake_handle_companion(channel, person_id, text, **kwargs):
        captured_attachments.extend(kwargs.get("attachments") or [])
        return "收到了两份附件"

    monkeypatch.setattr(chat_attachments, "describe_attachment", fake_describe)
    try:
        app = FastAPI()
        app.include_router(companion_router(db, orchestrator=SimpleNamespace(handle_companion=fake_handle_companion)))
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            ids = []
            for idx in range(3):
                r = await client.post(
                    "/companion/v1/attachments",
                    headers=headers,
                    json={"name": f"f{idx}.txt", "mime": "text/plain", "data": base64.b64encode(f"b{idx}".encode()).decode()},
                )
                assert r.status_code == 200
                ids.append(r.json()["id"])

            chat = await client.post(
                "/companion/v1/chat",
                headers=headers,
                json={"text": "帮我看下", "request_id": str(uuid4()), "attachments": ids},
            )
            assert chat.status_code == 200
            assert chat.json()["reply"] == "收到了两份附件"
            assert max_in_flight >= 2
            assert [s.data["attachment_context"] for s in captured_attachments] == [
                "ctx:f0.txt:b0", "ctx:f1.txt:b1", "ctx:f2.txt:b2"
            ]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_web_chat_stream_emits_ndjson_deltas_and_handles_guardrail(monkeypatch):
    from botheart.config import settings

    monkeypatch.setattr(settings, "admin_token", "test-admin-tok")

    class _FakeOrchestrator:
        async def handle_text(self, text: str, *, on_chunk=None) -> str:
            if text == "trigger_guard":
                raise GuardrailBlocked("预算已达上限")
            if on_chunk is not None:
                await on_chunk("status", "正在调用工具…")
                await on_chunk("delta", "你好，")
                await on_chunk("delta", "世界！")
            return "你好，世界！"

    from botheart.main import _OrchestratorRef

    app = FastAPI()
    ref = _OrchestratorRef(SimpleNamespace(orchestrator=_FakeOrchestrator()))
    app.include_router(create_api_router(WebDeps(db=None, llm=None, orchestrator=ref)))
    headers = {"Authorization": "Bearer test-admin-tok"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/chat/stream", headers=headers, json={"text": "打个招呼"})
        assert resp.status_code == 200
        assert "application/x-ndjson" in resp.headers.get("content-type", "")
        events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
        assert events == [
            {"type": "status", "text": "正在调用工具…"},
            {"type": "delta", "text": "你好，"},
            {"type": "delta", "text": "世界！"},
            {"type": "done", "reply": "你好，世界！"},
        ]

        blocked = await client.post("/api/chat/stream", headers=headers, json={"text": "trigger_guard"})
        assert blocked.status_code == 200
        b_events = [json.loads(line) for line in blocked.text.splitlines() if line.strip()]
        assert b_events == [{"type": "error", "detail": "预算已达上限"}]
