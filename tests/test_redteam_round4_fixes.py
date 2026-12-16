"""Defensive regression tests for Red-Team Round 4 security fixes."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from botheart.agent.orchestrator import AgentOrchestrator
from botheart.config import settings
from botheart.core import model_probe
from botheart.core.db import DB
from botheart.memory.autobiography import Autobiography
from botheart.memory.experience import ExperienceStore, PLATFORM_ID_MATCH
from botheart.memory.person_profile import PersonProfile
from botheart.memory.scope import resolve_sources
from botheart.memory.store import MemoryStore
from botheart.plugins.builtin import agentmeter as am_plugin
from botheart.plugins.builtin import agenda as agenda_plugin
from botheart.plugins.builtin import autonomous_reading as reading_plugin
from botheart.plugins.builtin import github_watch
from botheart.plugins.builtin import ysu as ysu_plugin
from botheart.schemas.memory import MemoryEntry, MemoryKind
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, text_segment
from botheart.tasks.image import _section_order, _task_sections
from botheart.tasks.store import TaskStore
from botheart.web import api as web_api
from botheart.web.api import WebDeps, create_api_router
from botheart.ysu.relay import _sanitize_login_view
from desktop.desktop_app import is_allowed_external_url
from desktop.panel_proxy import normalize_api_url


def test_agenda_and_ysu_regex_no_redos():
    evil_agenda = " " * 50 + "延后提醒 " + ("a " * 2000) + "明天?"
    evil_agenda2 = " " * 2000 + "a" * 2000
    evil_ysu = " " * 4000 + "不是课表!"

    t0 = time.perf_counter()
    assert agenda_plugin._REMINDER_COMMAND.fullmatch(evil_agenda) is None
    assert agenda_plugin._REMINDER_COMMAND.fullmatch(evil_agenda2) is None
    assert ysu_plugin.re.fullmatch(ysu_plugin._PHRASE_PATTERN, evil_ysu) is None
    assert ysu_plugin.re.fullmatch(ysu_plugin._AGENDA_SYNC_REQUEST, evil_ysu) is None
    assert time.perf_counter() - t0 < 0.2

    # Valid matches remain intact
    m1 = agenda_plugin._REMINDER_COMMAND.fullmatch("完成日程 线代作业")
    assert m1 is not None and m1.group(1) == "线代作业"
    m2 = agenda_plugin._REMINDER_COMMAND.fullmatch("线代作业已经交了！")
    assert m2 is not None and m2.group(2) == "线代作业"
    m3 = agenda_plugin._REMINDER_COMMAND.fullmatch("延后提醒 线代作业 30分钟")
    assert m3 is not None and m3.group(3) == "线代作业" and m3.group(4) == "30分钟"
    assert ysu_plugin.re.fullmatch(ysu_plugin._PHRASE_PATTERN, "帮我查一下今天课表") is not None
    assert ysu_plugin.re.fullmatch(ysu_plugin._AGENDA_SYNC_REQUEST, "请帮我同步燕大日程") is not None


@pytest.mark.asyncio
async def test_tasks_cross_group_claim_redacts_assignee_and_caps_tags(tmp_path):
    db = DB(str(tmp_path / "tasks.db"))
    await db.init()
    try:
        store = TaskStore(db)
        await store.init()
        huge_tags = [f"模块{i}\n" + "x" * 100 for i in range(25)]
        task = await store.create(
            "安全任务",
            assignee="",
            created_by="p_owner",
            created_by_name="Owner",
            source_channel="qqbot:group:g1",
            tags=huge_tags,
        )
        assert len(task["tags"]) <= 12
        assert all(len(t) <= 32 and "\n" not in t for t in task["tags"])

        # Owner claims or assigns task to secret user
        ok, _ = await store.claim(task["id"], "p_secret", "机密成员姓名")
        assert ok is True

        # Non-owner (redact_assignee=True) must NOT see secret assignee name/id
        ok2, msg_redacted = await store.claim(task["id"], "p_other", "路人", redact_assignee=True)
        assert ok2 is False
        assert "机密成员姓名" not in msg_redacted
        assert "p_secret" not in msg_redacted
        assert "他人" in msg_redacted

        # Owner (redact_assignee=False) still sees real assignee name
        ok3, msg_owner = await store.claim(task["id"], "p_owner", "Owner", redact_assignee=False)
        assert ok3 is False
        assert "机密成员姓名" in msg_owner
    finally:
        await db.close()


def test_tasks_image_section_order_handles_huge_digits_and_mixed_types():
    huge_mod = "模块" + "9" * 5000
    keys = [huge_mod, "模块10", "模块2", "模块Alpha", "其他任务"]
    ordered = sorted(keys, key=lambda n: (n == "其他任务", _section_order(n)))
    assert ordered[-1] == "其他任务"
    sections = _task_sections([{"tags": ["模块" + "长" * 200]}], "P")
    assert all(len(k) <= 40 for k in sections)


@pytest.mark.asyncio
async def test_withdraw_messages_clears_compaction_memory_and_attempts(tmp_path, monkeypatch):
    db = DB(str(tmp_path / "withdraw.db"))
    await db.init()
    mem = MemoryStore(db, SimpleNamespace(available=False))
    admin_token = "rt4-withdraw-admin-token"
    monkeypatch.setattr(settings, "admin_token", admin_token)
    try:
        ck = "qqbot:private:owner1"
        await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_owner", "Owner"))
        await db.execute(
            "INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)",
            ("p_owner", "qqbot", "owner1"),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, ts) VALUES(?,?,?,?,?,?,?)",
            ("m1", ck, "user", "秘密原文", "owner1", "Owner", time.time()),
        )
        await db.execute(
            "INSERT INTO compaction_attempt_sources(channel_key, message_id) VALUES(?,?)",
            (ck, "m1"),
        )
        comp = MemoryEntry(
            person_id="p_owner",
            kind=MemoryKind.SEMANTIC,
            content="旧压缩摘要包含秘密原文",
            source_type="compaction",
            source_channel=ck,
            source_message_id="m_old",
        )
        await mem.add(comp)

        app = FastAPI()
        deps = WebDeps(db=db, llm=SimpleNamespace(mock=True), settings=settings, memory=mem)
        app.include_router(create_api_router(deps))

        def _call():
            with TestClient(app) as tc:
                resp = tc.post(
                    "/api/forget",
                    headers={"Authorization": f"Bearer {admin_token}"},
                    json={"channel_key": ck, "message_ids": ["m1"]},
                )
                assert resp.status_code == 200
                return resp.json()

        data = await asyncio.to_thread(_call)
        assert data["memories"] >= 1
        assert await db.query_one("SELECT id FROM memories WHERE id=?", (comp.id,)) is None
        assert await db.query_one("SELECT 1 FROM compaction_attempt_sources WHERE channel_key=?", (ck,)) is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_persist_compaction_memory_checks_state_and_sources_atomically(tmp_path):
    db = DB(str(tmp_path / "comp.db"))
    await db.init()
    mem = MemoryStore(db, SimpleNamespace(available=False))
    try:
        ck = "qqbot:private:owner1"
        await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_owner", "Owner"))
        await db.execute(
            "INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)",
            ("p_owner", "qqbot", "owner1"),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, ts, recalled_at, restored_at) "
            "VALUES(?,?,?,?,?,?,0,0)",
            ("m1", ck, "user", "hello", "owner1", time.time()),
        )

        orch = AgentOrchestrator.__new__(AgentOrchestrator)
        orch.db = db
        orch.memory_store = mem

        # 1) Without kv compacted state -> must NOT persist
        await orch._persist_compaction_memory(ck, "summary", ["hello"], ["m1"])
        assert await db.query("SELECT id FROM memories WHERE source_type='compaction'") == []

        # 2) With kv compacted state but source deleted/restored -> must NOT persist
        await db.kv_set(f"compacted:{ck}", json.dumps({"summary": "summary", "key_messages": []}))
        await db.execute("UPDATE messages SET restored_at=? WHERE id='m1'", (time.time(),))
        await orch._persist_compaction_memory(ck, "summary", ["hello"], ["m1"])
        assert await db.query("SELECT id FROM memories WHERE source_type='compaction'") == []

        # 3) With valid kv state & live source -> persists cleanly
        await db.execute("UPDATE messages SET restored_at=0 WHERE id='m1'")
        await orch._persist_compaction_memory(ck, "summary", ["hello"], ["m1"])
        rows = await db.query("SELECT id FROM memories WHERE source_type='compaction'")
        assert len(rows) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_restored_trash_excluded_from_scope_autobiography_profile_and_cross_channel(tmp_path):
    db = DB(str(tmp_path / "restored.db"))
    await db.init()
    try:
        ck1 = "qqbot:private:owner1"
        ck2 = "companion:private:owner1"
        now = time.time()
        await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_owner", "Owner"))
        await db.execute(
            "INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)",
            ("p_owner", "qqbot", "owner1"),
        )
        await db.execute(
            "INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)",
            ("p_owner", "companion", "owner1"),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, ts, recalled_at, restored_at) "
            "VALUES(?,?,?,?,?,?,0,?)",
            ("m_restored", ck1, "user", "已被删后恢复的敏感词", "owner1", now - 10, now - 5),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, ts, recalled_at, restored_at) "
            "VALUES(?,?,?,?,?,?,0,0)",
            ("m_live", ck1, "user", "正常消息", "owner1", now - 2),
        )

        # scope.resolve_sources rejects restored message
        with pytest.raises(ValueError):
            await resolve_sources(db, "p_owner", ck1, ["message:m_restored"])

        # Autobiography recent/search/read omit restored message
        auto = Autobiography(db)
        await auto.initialize()
        recent = await auto.recent("p_owner", ck1, limit=10)
        assert [r["id"] for r in recent] == ["message:m_live"]
        found = await auto.search("p_owner", ck1, "敏感词", limit=10)
        assert found == []
        read_res = await auto.read("p_owner", ck1, "message:m_live", neighbors=5)
        assert all(item["id"] != "message:m_restored" for item in read_res["before"] + read_res["after"])

        # PersonProfile.raw_records omits restored message
        prof = PersonProfile(db)
        raw = await prof.raw_records("p_owner", ck1)
        assert all(item["source_id"] != "message:m_restored" for item in raw)

        # Orchestrator._owner_cross_channel_context omits restored message
        orch = AgentOrchestrator.__new__(AgentOrchestrator)
        orch.db = db
        orch._pending_burst_message_ids = AsyncMock(return_value=set())
        msg_ck2 = ChatMessage(
            platform=Platform.COMPANION,
            channel=ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="owner1"),
            sender_id="owner1",
            sender_name="Owner",
            raw_text="hi",
            segments=[text_segment("hi")],
        )
        ctx_text = await orch._owner_cross_channel_context(msg_ck2, [ck1, ck2], set())
        assert "已被删后恢复的敏感词" not in ctx_text
        assert "正常消息" in ctx_text
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_autonomous_reading_reflections_and_user_provided_gated(monkeypatch):
    monkeypatch.setattr(settings, "reading_enabled", True)
    fake_work = SimpleNamespace(id="private_doc", title="私密书", author="主人", kind="note", tags=[], text="user_provided")
    fake_service = SimpleNamespace(
        catalog={"private_doc": fake_work},
        search_adopted_reflections=AsyncMock(return_value=[{"id": "r1", "topic": "秘密", "question": "Q", "answer": "A"}]),
    )
    orch = SimpleNamespace(reading=fake_service)

    stranger_msg = ChatMessage(
        platform=Platform.QQBOT,
        channel=ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="stranger"),
        sender_id="stranger",
        sender_name="S",
        raw_text="hi",
        segments=[text_segment("hi")],
    )
    owner_group_msg = ChatMessage(
        platform=Platform.QQBOT,
        channel=ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.GROUP, channel_id="g1"),
        sender_id="owner1",
        sender_name="Owner",
        raw_text="hi",
        segments=[text_segment("hi")],
    )
    owner_priv_msg = ChatMessage(
        platform=Platform.QQBOT,
        channel=ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner1"),
        sender_id="owner1",
        sender_name="Owner",
        raw_text="hi",
        segments=[text_segment("hi")],
    )

    ctx_stranger = SimpleNamespace(msg=stranger_msg, orchestrator=orch, is_owner=AsyncMock(return_value=False))
    ctx_group = SimpleNamespace(msg=owner_group_msg, orchestrator=orch, is_owner=AsyncMock(return_value=True))
    ctx_owner = SimpleNamespace(msg=owner_priv_msg, orchestrator=orch, is_owner=AsyncMock(return_value=True))
    ctx_internal_none = SimpleNamespace(msg=None, orchestrator=orch, is_owner=AsyncMock(return_value=False))

    # Non-owner & owner-group blocked from reflections & user_provided read
    assert "error" in json.loads(await reading_plugin._autonomous_reading(ctx_stranger, action="reflections"))
    assert "error" in json.loads(await reading_plugin._autonomous_reading(ctx_group, action="reflections"))
    assert "error" in json.loads(
        await reading_plugin._autonomous_reading(ctx_stranger, action="read", work_id="private_doc", source="viewpoints")
    )
    assert "error" in json.loads(
        await reading_plugin._autonomous_reading(ctx_group, action="read", work_id="private_doc", source="viewpoints")
    )
    # Owner private allowed for reflections
    ok_res = json.loads(await reading_plugin._autonomous_reading(ctx_owner, action="reflections"))
    assert len(ok_res["reflections"]) == 1
    # Direct internal call with msg=None preserved for existing tests
    ok_none = json.loads(await reading_plugin._autonomous_reading(ctx_internal_none, action="reflections"))
    assert len(ok_none["reflections"]) == 1


def test_model_probe_persist_atomic_no_tmp_leftover(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("BOTHEART_LLM_MODEL=old-model\nSECRET=keep\n", encoding="utf-8")
    model_probe._persist(env_file, {"BOTHEART_LLM_MODEL": "new-model-v2"})
    content = env_file.read_text(encoding="utf-8")
    assert "BOTHEART_LLM_MODEL=new-model-v2" in content
    assert "SECRET=keep" in content
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != ".env"]
    assert leftovers == []


@pytest.mark.asyncio
async def test_platform_id_match_rejects_empty_and_comma(tmp_path):
    db = DB(str(tmp_path / "exp.db"))
    await db.init()
    try:
        ck = "qqbot:private:u1"
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, ts, platform_msg_id) VALUES(?,?,?,?,?,?,?)",
            ("m_empty", ck, "user", "keep me", "u1", time.time(), ""),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, ts, platform_msg_id) VALUES(?,?,?,?,?,?,?)",
            ("m_real", ck, "user", "real msg", "u1", time.time(), "100,101"),
        )
        store = ExperienceStore(db)
        assert await store.recall_messages(ck, "") == 0
        assert await store.recall_messages(ck, "   ") == 0
        assert await store.recall_messages(ck, "100,101") == 0
        # Direct SQL PLATFORM_ID_MATCH never matches empty platform_msg_id
        rows = await db.query(
            f"SELECT id FROM messages WHERE {PLATFORM_ID_MATCH.format(column='platform_msg_id')}", ("",)
        )
        assert rows == []
        # Valid single token still matches
        assert await store.recall_messages(ck, "101") == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_agentmeter_and_github_watch_bg_fail_closed_for_unbound_stranger(tmp_path, monkeypatch):
    db = DB(str(tmp_path / "bg.db"))
    await db.init()
    monkeypatch.setattr(settings, "owner_binding", "")
    try:
        ch_stranger = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="stranger999")
        ch_owner = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner1")
        await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_owner", "Owner"))
        await db.execute(
            "INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)",
            ("p_owner", "qqbot", "owner1"),
        )
        ctx = SimpleNamespace(db=db)
        assert await am_plugin._bg_channel_allowed(ctx, db, ch_stranger) is False
        assert await am_plugin._bg_channel_allowed(ctx, db, ch_owner) is True
        assert await github_watch._bg_channel_enabled(ctx, ch_stranger) is False
        assert await github_watch._bg_channel_enabled(ctx, ch_owner) is True
    finally:
        await db.close()


def test_ysu_relay_sanitize_login_view():
    valid_png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 16).decode("ascii")
    valid_id = "a" * 32
    assert _sanitize_login_view({"state": "ready", "extra": "ignored"}) == {"state": "ready"}
    assert _sanitize_login_view({"state": "captcha", "id": valid_id, "image": valid_png_b64}) == {
        "state": "captcha",
        "id": valid_id,
        "image": valid_png_b64,
    }
    assert _sanitize_login_view({"state": "mfa", "id": valid_id, "method": "sms"}) == {
        "state": "mfa",
        "id": valid_id,
        "method": "sms",
    }
    # Invalid states / payloads fail closed
    assert _sanitize_login_view({"state": "evil_state"}) == {"state": "unavailable"}
    assert _sanitize_login_view({"state": "captcha", "id": "not-hex", "image": valid_png_b64}) == {"state": "unavailable"}
    assert _sanitize_login_view({"state": "captcha", "id": valid_id, "image": "AAAA"}) == {"state": "unavailable"}
    assert _sanitize_login_view({"state": "mfa", "id": valid_id, "method": "email"}) == {"state": "unavailable"}


def test_desktop_url_hardening_and_web_api_urlsplit():
    assert hasattr(web_api, "urlsplit")
    assert normalize_api_url("http://127.0.0.1:18080") == "http://127.0.0.1:18080"
    assert normalize_api_url("http://localhost:18080") == "http://localhost:18080"
    assert normalize_api_url("https://bot.example.ts.net:8443") == "https://bot.example.ts.net:8443"
    with pytest.raises(ValueError):
        normalize_api_url("http://bot.example.ts.net:8000")
    with pytest.raises(ValueError):
        normalize_api_url("https://@bot.example.ts.net")
    with pytest.raises(ValueError):
        normalize_api_url("http://:@127.0.0.1:18080")

    assert is_allowed_external_url("https://bot.tail123.ts.net/panel") is True
    assert is_allowed_external_url("http://127.0.0.1:18080/") is True
    assert is_allowed_external_url("https://@bot.tail123.ts.net/panel") is False
    assert is_allowed_external_url("http://:@127.0.0.1:18080/") is False


# -------- Round 5 bypass & sibling hardening regression tests --------


def test_r5_ysu_agenda_reminder_change_no_cubic_redos():
    evil = "暂停燕大课程提醒" + (" " * 3000) + "。x"
    t0 = time.perf_counter()
    assert ysu_plugin.re.fullmatch(ysu_plugin._AGENDA_REMINDER_CHANGE, evil) is None
    assert time.perf_counter() - t0 < 0.1

    m1 = ysu_plugin.re.fullmatch(ysu_plugin._AGENDA_REMINDER_CHANGE, "暂停燕大课程提醒 线性代数")
    assert m1 is not None and m1.group(1) == "暂停" and m1.group(2) == "线性代数"
    m2 = ysu_plugin.re.fullmatch(ysu_plugin._AGENDA_REMINDER_CHANGE, "体育课不上了")
    assert m2 is not None and m2.group(3) == "体育课"


@pytest.mark.asyncio
async def test_r5_restored_trash_excluded_from_experience_and_companion_sync(tmp_path):
    from botheart.identity.companion import CompanionDevices
    from botheart.memory.experience import valid_experience_sql
    from botheart.web.companion import companion_router

    db = DB(str(tmp_path / "r5_exp.db"))
    await db.init()
    try:
        ck = "qqbot:private:owner1"
        now = time.time()
        await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_owner", "Owner"))
        await db.execute(
            "INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)",
            ("p_owner", "qqbot", "owner1"),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, ts, recalled_at, restored_at, origin) "
            "VALUES(?,?,?,?,?,?,0,?,?)",
            ("m_restored_notice", ck, "assistant", "被恢复的提醒不应再推送", "bot", now - 60, now - 30, "reminder"),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, ts, recalled_at, restored_at, origin) "
            "VALUES(?,?,?,?,?,?,0,0,?)",
            ("m_live_notice", ck, "assistant", "正常提醒", "bot", now - 10, "reminder"),
        )

        # ExperienceStore.capture_messages must skip restored_at > 0
        store = ExperienceStore(db)
        captured = await store.capture_messages(limit=20)
        assert captured == 1
        rows = await db.query(
            f"SELECT id, content FROM experiences e WHERE {valid_experience_sql('e')}"
        )
        assert all("被恢复的提醒不应再推送" not in r["content"] for r in rows)

        # Even if an experience is manually linked to a restored message, valid_experience_sql excludes it
        await db.execute(
            "INSERT INTO experiences(id, source_key, episode_id, actor, person_id, channel_key, content, outcome, occurred_at, invalidated_at) "
            "VALUES('e_bad','msg:m_restored_notice','ep1','self','p_owner',?,'秘密','',?,0)",
            (ck, now - 60),
        )
        await db.execute(
            "INSERT INTO experience_sources(experience_id, message_id) VALUES('e_bad', 'm_restored_notice')"
        )
        valid_ids = [r["id"] for r in await db.query(f"SELECT id FROM experiences e WHERE {valid_experience_sql('e')}")]
        assert "e_bad" not in valid_ids

        # Companion /companion/v1/messages sync_state excludes restored_at > 0 notices
        devices = CompanionDevices(db)
        dev_tok = await devices.redeem(await devices.issue("qqbot", "owner1"), label="TestPhone")
        app = FastAPI()
        app.include_router(companion_router(db, SimpleNamespace()))

        def _fetch():
            with TestClient(app) as tc:
                resp = tc.get("/companion/v1/messages", headers={"Authorization": f"Bearer {dev_tok}"})
                assert resp.status_code == 200
                return resp.json()

        payload = await asyncio.to_thread(_fetch)
        notice_texts = [n["text"] for n in payload["sync_state"]["recent_notices"]]
        assert all("被恢复的提醒不应再推送" not in t for t in notice_texts)
        assert any("正常提醒" in t for t in notice_texts)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_r5_ysu_relay_rejects_duplicate_content_encoding_and_deep_json():
    import gzip
    from aiohttp.test_utils import TestClient, TestServer
    from botheart.ysu.relay import create_app

    token = "b" * 32
    execute = AsyncMock(return_value="ok")
    login = AsyncMock()
    login.is_frozen = lambda: False
    login.status.return_value = {"state": "idle"}

    async with TestClient(TestServer(create_app(token, execute, login=login))) as client:
        gz_payload = gzip.compress(b"schedule today")
        # Duplicate Content-Encoding: identity + gzip must be rejected with 415
        async with client.post(
            "/query",
            data=gz_payload,
            headers=[
                ("Authorization", f"Bearer {token}"),
                ("Content-Type", "text/plain"),
                ("Content-Encoding", "identity"),
                ("Content-Encoding", "gzip"),
            ],
        ) as resp:
            assert resp.status == 415
        execute.assert_not_awaited()

        # Deeply nested JSON (exceeding Python recursion limit) returns 400 cleanly instead of 500
        deep = "[" * 5000 + "]" * 5000
        async with client.post(
            "/login",
            data=deep,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        ) as resp:
            assert resp.status in (400, 413)


def test_r5_desktop_external_url_handles_malformed_url_without_raising():
    assert is_allowed_external_url("http://[::1/") is False
    assert is_allowed_external_url("https://bot.tail.ts.net:99999/") is False


@pytest.mark.asyncio
async def test_r5_record_action_aborts_on_recalled_or_restored_or_trashed_source_and_comm_feedback_rejects_restored(tmp_path):
    from botheart.agent.communication_feedback import CommunicationFeedback
    from botheart.schemas.growth import GrowthContext

    db = DB(str(tmp_path / "r5_action_fb.db"))
    await db.init()
    try:
        ck = "qqbot:private:owner1"
        now = time.time()
        await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_owner", "Owner"))
        await db.execute(
            "INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)",
            ("p_owner", "qqbot", "owner1"),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, ts, recalled_at, restored_at) "
            "VALUES(?,?,?,?,?,?,?,0)",
            ("m_recalled", ck, "user", "撤回消息", "owner1", now - 20, now - 10),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, ts, recalled_at, restored_at) "
            "VALUES(?,?,?,?,?,?,0,?)",
            ("m_restored", ck, "user", "恢复查看消息", "owner1", now - 15, now - 5),
        )
        await db.execute(
            "INSERT INTO message_trash(id, channel_key, role, sender_id, platform_msg_id, deleted_at, recalled_at, snapshot) "
            "VALUES(?,?,?,?,?,?,0,NULL)",
            ("m_trashed", ck, "user", "owner1", "", now - 3),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, ts, recalled_at, restored_at) "
            "VALUES(?,?,?,?,?,?,0,0)",
            ("m_live", ck, "user", "有效消息", "owner1", now - 1),
        )

        store = ExperienceStore(db)
        gctx = GrowthContext(person_id="p_owner", channel_key=ck)
        assert await store.record_action(
            source_key="act:rec", context=gctx, episode_id="", name="search",
            outcome="succeeded", content="leaked_recalled", source_message_ids=["m_recalled"],
        ) is None
        assert await store.record_action(
            source_key="act:res", context=gctx, episode_id="", name="search",
            outcome="succeeded", content="leaked_restored", source_message_ids=["m_restored"],
        ) is None
        assert await store.record_action(
            source_key="act:trash", context=gctx, episode_id="", name="search",
            outcome="succeeded", content="leaked_trashed", source_message_ids=["m_trashed"],
        ) is None
        assert await store.visible(gctx) == []

        # Valid live source succeeds and links experience_sources properly
        ok_exp = await store.record_action(
            source_key="act:live", context=gctx, episode_id="", name="search",
            outcome="succeeded", content="ok_live", source_message_ids=["m_live"],
        )
        assert ok_exp is not None
        links = await db.query("SELECT message_id FROM experience_sources WHERE experience_id=?", (ok_exp.id,))
        assert [r["message_id"] for r in links] == ["m_live"]

        # CommunicationFeedback rejects restored_at > 0
        fb = CommunicationFeedback(db, llm=SimpleNamespace())
        src_restored = await fb._source("m_restored")
        assert await fb._source_problem(src_restored, "p_owner", ck) == "source_restored"
        src_live = await fb._source("m_live")
        assert await fb._source_problem(src_live, "p_owner", ck) == ""
    finally:
        await db.close()
