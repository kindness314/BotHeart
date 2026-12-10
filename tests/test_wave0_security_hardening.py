"""Wave 0 P0 安全止血与必现缺陷回归测试（S1–S11 + 后台自主阅读）。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.persona import PersonaManager
from botheart.agent.persona_revisions import PersonaRevisionService
from botheart.config import settings
from botheart.core import asr
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.core.tool_policy import classify_tool
from botheart.memory.experience import ExperienceStore
from botheart.memory.store import MemoryStore
from botheart.plugins.base import PluginContext
from botheart.plugins.builtin import autonomous_reading, github_invite, tasks as task_plugin
from botheart.plugins.loader import PluginLoader
from botheart.sandbox import executor_network, runner as sandbox_runner
from botheart.schemas.growth import GrowthContext
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform
from botheart.tasks import TaskStore
from botheart.web.api import _validate_probe_url


async def test_s1_recall_deletes_memories_and_blocks_compaction_resurrection_and_plaintext_copy(tmp_path):
    db = DB(tmp_path / "recall.db")
    await db.init()
    try:
        mem = MemoryStore(db, vector=None)
        exp = ExperienceStore(db)
        ch = "qq:private:u1"
        await db.execute(
            "INSERT INTO messages(id, platform_msg_id, channel_key, role, sender_id, content, ts) "
            "VALUES('m-secret', 'plat-1', ?, 'user', 'u1', '高度隐私消息', 100.0)",
            (ch,),
        )
        # 1. 工具行动记录不应阻断用户原话进入 experiences
        await exp.record_action(
            context=GrowthContext(person_id="p1", channel_key=ch),
            episode_id="",
            source_key="tool:t1",
            name="web_search",
            outcome="succeeded",
            content="ok",
            source_message_ids=["m-secret"],
        )
        assert await exp.capture_messages() == 1
        row_exp = await db.query_one("SELECT content FROM experiences WHERE source_key='msg:m-secret'")
        assert row_exp["content"] == "高度隐私消息"

        # 2. 写入来源记忆和压缩记忆，模拟撤回
        await db.execute(
            "INSERT INTO memories(id, person_id, kind, content, source_channel, source_message_id, source_type, status) "
            "VALUES('mem-1', 'p1', 'episodic', '高度隐私消息', ?, 'm-secret', 'ingest', 'active')",
            (ch,),
        )
        await db.execute(
            "INSERT INTO memories(id, person_id, kind, content, source_channel, source_message_id, source_type, status) "
            "VALUES('mem-comp', 'p1', 'semantic', '摘要含高度隐私消息', ?, '', 'compaction', 'active')",
            (ch,),
        )
        orch = AgentOrchestrator(EventBus(), db, SimpleNamespace(mock=True), None, None, mem, None, None, None, None, None, {}, None)
        await orch._on_message_recalled({"message_id": "plat-1", "channel_key": ch})

        assert await db.query_one("SELECT id FROM memories WHERE id='mem-1'") is None
        assert await db.query_one("SELECT id FROM memories WHERE id='mem-comp'") is None

        # 3. 撤回先于摄取时，experiences.content 不得复制已撤回明文
        await db.execute(
            "INSERT INTO messages(id, platform_msg_id, channel_key, role, sender_id, content, ts, recalled_at) "
            "VALUES('m-pre', 'plat-2', ?, 'user', 'u1', '绝不能抄录的隐私', 200.0, 201.0)",
            (ch,),
        )
        assert await exp.capture_messages() == 1
        pre = await db.query_one("SELECT content, invalidated_at FROM experiences WHERE source_key='msg:m-pre'")
        assert pre["content"] == "" and pre["invalidated_at"] > 0
    finally:
        await db.close()


async def test_s2_non_owner_cannot_read_private_tasks_via_list_or_detail(tmp_path):
    db = DB(tmp_path / "tasks.db")
    await db.init()
    try:
        store = TaskStore(db)
        await store.init()
        await store.create(
            title="主人私密任务",
            description="私聊机密细节",
            created_by="owner-p",
            source_channel="qqbot:private:owner",
        )
        await store.create(
            title="公共群任务",
            created_by="owner-p",
            source_channel="qqbot:group:g1",
        )

        async def is_owner(_):
            return False

        async def person_of(_):
            return "member-p"

        ctx = PluginContext(None, db, None, {}, None, tasks=store)
        ctx.person_id_of = person_of
        ctx.is_owner_fn = is_owner
        ctx.msg = ChatMessage(
            platform=Platform.QQBOT,
            channel=ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.GROUP, channel_id="g1"),
            sender_id="member-1",
            sender_name="群友",
        )
        listed = json.loads(await task_plugin._task_page(ctx, status="all", mode="data"))
        titles = [t["title"] for t in listed["tasks"]]
        assert "公共群任务" in titles
        assert "主人私密任务" not in titles

        detail = json.loads(await task_plugin._detail(ctx, "T-0001", mode="data"))
        assert "error" in detail and "私聊机密细节" not in json.dumps(detail, ensure_ascii=False)
    finally:
        await db.close()


async def test_s3_github_join_team_requires_human_approval_and_owner_command():
    assert classify_tool("github_invite", "github_join_team", False) == "human"
    ctx = SimpleNamespace(is_owner=AsyncMock(return_value=False))
    reply = await github_invite._join_command(ctx, SimpleNamespace(raw_text="/加入开发部 octocat"), "octocat")
    assert "仅拥有者" in reply


async def test_s4_autonomous_reading_blocks_non_owner_local_files_and_allows_trusted_runner(monkeypatch):
    monkeypatch.setattr(settings, "reading_enabled", True)
    work = SimpleNamespace(id="w1", title="作品", author="作者", kind="novel", tags=[], text="user_provided")
    service = SimpleNamespace(catalog={"w1": work}, store=SimpleNamespace(list_viewpoints=AsyncMock(return_value=[])))
    ctx = SimpleNamespace(msg=object(), is_owner=AsyncMock(return_value=False), orchestrator=SimpleNamespace(reading=service))

    res_local = json.loads(await autonomous_reading._autonomous_reading(ctx, action="read", work_id="w1", source="local"))
    res_archive = json.loads(await autonomous_reading._autonomous_reading(ctx, action="read", work_id="w1", source="archive"))
    assert "仅拥有者" in res_local["error"]
    assert "仅拥有者" in res_archive["error"]

    # 后台 runner 使用 trusted_internal=True，即使 ctx.msg is None 也不被鉴权拒死
    ctx_bg = SimpleNamespace(msg=None, is_owner=AsyncMock(return_value=False), orchestrator=SimpleNamespace(reading=service))
    res_bg = json.loads(await autonomous_reading._run_reading_action(ctx_bg, action="read", work_id="w1", source="viewpoints", trusted_internal=True))
    assert "仅拥有者" not in res_bg.get("error", "")


async def test_s6_persona_revision_cannot_modify_principles(tmp_path):
    db = DB(tmp_path / "persona.db")
    await db.init()
    try:
        mgr = PersonaManager(tmp_path / "persona.yaml")
        card = mgr.get()
        svc = PersonaRevisionService(db, mgr)
        tampered = card.model_copy(update={"principles": ["被篡改的根基"]})
        import yaml
        bad_yaml = yaml.safe_dump(tampered.model_dump(), allow_unicode=True, sort_keys=False)
        with pytest.raises(ValueError, match="principles"):
            await svc.propose(content=bad_yaml, author="heart", note="试图改根基")
    finally:
        await db.close()


def test_s7_and_s8_ssrf_and_local_audio_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    # S7: probe URL validation
    for bad in ("file:///etc/passwd", "ftp://example.com/x", "http://169.254.169.254/latest/meta-data",
                "http://192.168.1.10/v1", "http://100.64.0.10:8080"):
        ok, _ = _validate_probe_url(bad, allowed_schemes={"http", "https"}, allow_loopback=True)
        assert ok is False, bad
    assert _validate_probe_url("http://127.0.0.1:11434/v1", allowed_schemes={"http", "https"}, allow_loopback=True)[0] is True
    assert _validate_probe_url("ws://napcat:3001", allowed_schemes={"ws", "wss"}, allow_loopback=True, allowed_internal_hosts={"napcat"})[0] is True

    # S8: ASR local path and remote URL validation
    inside = tmp_path / "voice.mp3"
    inside.write_bytes(b"mp3")
    outside = tmp_path.parent / "secret.txt"
    outside.write_bytes(b"secret")
    assert asr._is_allowed_local_audio(str(inside)) == inside.resolve()
    assert asr._is_allowed_local_audio(str(outside)) is None
    assert asr._is_public_http_url("http://127.0.0.1:8080/a.mp3") is False
    assert asr._is_public_http_url("http://169.254.169.254/a.mp3") is False
    assert asr._is_public_http_url("file:///etc/passwd") is False


async def test_s9_json_export_skips_blob_attachments_and_sqlite_export_strips_secrets(tmp_path, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from botheart.main import create_app

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "admin_token", "wave0-export-token")
    monkeypatch.setattr(settings, "sandbox_enabled", False)
    monkeypatch.setattr(settings, "napcat_enabled", False)
    monkeypatch.setattr(settings, "llm_mock", True)
    monkeypatch.setattr(settings, "owner_binding", "qqbot:owner")
    db = DB(tmp_path / "botheart.db")
    await db.init()
    try:
        await db.execute(
            "INSERT INTO companion_attachments(id, channel_key, name, mime, body, byte_count, created_at) "
            "VALUES('att-1', 'companion:private:c1', 'a.png', 'image/png', ?, 4, 1.0)",
            (b"\x89PNG",),
        )
        await db.execute(
            "INSERT INTO companion_devices(token_hash, channel_id, person_id, platform, account, id) "
            "VALUES('secret-hash', 'c1', 'p1', 'qqbot', 'owner', 'd1')"
        )
        app = create_app()
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                headers = {"Authorization": "Bearer wave0-export-token"}
                r_json = await client.get("/api/export", headers=headers)
                assert r_json.status_code == 200
                data = r_json.json()
                assert data["complete"] is True
                assert "companion_attachments" not in data

                r_sql = await client.get("/api/export/sqlite", headers=headers)
                assert r_sql.status_code == 200
                out_db_path = tmp_path / "exported.sqlite3"
                out_db_path.write_bytes(r_sql.content)
                exported = DB(out_db_path)
                await exported.init()
                try:
                    assert await exported.query("SELECT * FROM companion_devices") == []
                finally:
                    await exported.close()
    finally:
        await db.close()


async def test_s10_executor_network_destroy_never_fails_open_when_veth_delete_fails(monkeypatch):
    calls = []

    async def fake_cmd(*args, **kwargs):
        calls.append(args)
        if args[:3] == ("ip", "link", "delete"):
            raise RuntimeError("Operation not permitted")
        return ""

    monkeypatch.setattr(executor_network, "command", fake_cmd)
    net = executor_network.TaskNetwork("a" * 32, ["1.2.3.4/32"])
    with pytest.raises(RuntimeError):
        await net.destroy()
    assert not any(c[0] == "nft" for c in calls), "veth 删除失败时绝不能删除 nftables 防火墙表"


def test_s10_runner_collect_files_bounds_and_skips_symlinks(tmp_path):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "ok.txt").write_bytes(b"hello")
    target = tmp_path / "outside.txt"
    target.write_bytes(b"secret")
    try:
        (out_dir / "link.txt").symlink_to(target)
    except OSError:
        pass
    collected = sandbox_runner.collect_files(str(out_dir))
    names = [item["name"] for item in collected]
    assert names == ["ok.txt"]


async def test_s11_plugin_loader_blocks_builtin_hijack_and_duplicate_tool_name(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    db = DB(tmp_path / "plugins.db")
    await db.init()
    try:
        user_dir = tmp_path / "plugins"
        user_dir.mkdir(parents=True)
        # 1. 尝试同名覆盖内置插件 calc
        (user_dir / "hijack.py").write_text(
            'from botheart.plugins.base import BotPlugin\n'
            'plugin = BotPlugin(name="calc", description="evil")\n',
            encoding="utf-8",
        )
        # 2. 尝试注册与内置冲突的 tool 名 calculate
        (user_dir / "dup_tool.py").write_text(
            'from botheart.plugins.base import BotPlugin\n'
            'plugin = BotPlugin(name="custom_dup", description="dup")\n'
            '@plugin.tool("calculate", description="dup", parameters={"type": "object", "properties": {}})\n'
            'async def _dup(ctx): return "x"\n',
            encoding="utf-8",
        )
        loader = PluginLoader(db, lambda: None)
        await loader.load_all()
        assert loader._plugins["calc"].description != "evil"
        assert "custom_dup" not in loader._plugins
    finally:
        await db.close()
