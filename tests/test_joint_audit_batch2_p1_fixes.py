"""联合审计 Batch 2（核心数据库、NodeHub、费用护栏与生命周期 P1）回归测试。"""
from __future__ import annotations

import asyncio
import base64
import json
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from botheart.config import settings
from botheart.core.approval import ApprovalService, invalidate_approvals_for_messages
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.core.nodes import NodeCallError, NodeHub, NodeRouteRule, _ReverseWsSession
from botheart.guardrails import GuardrailBlocked, GuardrailService
from botheart.memory.experience import ExperienceStore, GrowthContext
from botheart.memory.store import MemoryStore
from botheart.schemas.message import ChannelType, ChatChannel, Platform
from botheart.web.api import WebDeps, create_api_router
from botheart.web.companion import _attachment_blob_path


@pytest.mark.asyncio
async def test_p1_db_read_conn_isolated_and_cancel_rolls_back(tmp_path):
    """P1-DB-1 & P1-DB-2: 文件库使用独立只读连接防脏读，且独立写取消后强制回滚不污染后续写。"""
    db = DB(tmp_path / "iso.db")
    await db.init()
    try:
        assert db._read_conn is not None
        assert db._read_conn is not db._conn

        # 模拟独立写中途被取消（写入未提交即取消）
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _half_write(conn, commit):
            await conn.execute("INSERT INTO kv(key, value) VALUES('ghost', 'uncommitted')")
            entered.set()
            await release.wait()
            if commit:
                await conn.commit()

        task = asyncio.create_task(db._run_write(_half_write))
        await entered.wait()
        # 独立只读连接绝不能看到未提交写（零脏读）
        assert await db.kv_get("ghost") is None

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # 后续独立写必须正常提交，且 ghost 已被回滚绝不会顺带提交
        await db.kv_set("clean", "yes")
        assert await db.kv_get("clean") == "yes"
        assert await db.kv_get("ghost") is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p1_node_welcome_before_publish_and_close_wakes_waiters_and_json_1mib(tmp_path):
    """P1-NODE-1/2/3: welcome 先于注册发送；close 立即唤醒只读等待者为 NODE_OFFLINE；JSON 响应限 1 MiB。"""
    hub = NodeHub(tmp_path / "nodes.json")
    rec, tok = hub.register_node(node_id="n1", title="Node 1", transport_mode="reverse_ws")

    seen_published_during_welcome = []

    class _ProbeWS:
        def __init__(self):
            self.sent = []

        async def send_text(self, raw: str):
            msg = json.loads(raw)
            self.sent.append(msg)
            if msg.get("type") == "welcome":
                seen_published_during_welcome.append("n1" in hub._sessions)

        async def close(self, code: int = 1000):
            pass

    ws = _ProbeWS()
    sess = await hub.attach_ws_session(
        rec,
        ws,
        instance_id="inst-1",
        agent_version="1.0",
        services_raw=[],
        token=tok,
        welcome_limits={"max_concurrency": 1, "max_control_bytes": 65536, "max_response_bytes": 8 * 1024 * 1024, "heartbeat_interval_ms": 20000},
    )
    assert seen_published_during_welcome == [False]
    assert hub._sessions.get("n1") is sess

    # P1-NODE-2: 1 槽位占满时，排队中的 read_only 在 close() 时立即返回 NODE_OFFLINE
    route_ro = NodeRouteRule(id="r_ro", method="GET", path="/status", semantics="read_only")
    sess_small = _ReverseWsSession(
        "n1", ws, session_id="s1", generation=2, instance_id="i", agent_version="1",
        declared_services={"svc": [route_ro]}, max_concurrency=1,
    )
    t1 = asyncio.create_task(
        sess_small.dispatch_http(
            service="svc", route=route_ro, method="GET", path="/status",
            query={}, headers={}, body=b"", timeout_s=5.0,
        )
    )
    await asyncio.sleep(0.05)
    t2 = asyncio.create_task(
        sess_small.dispatch_http(
            service="svc", route=route_ro, method="GET", path="/status",
            query={}, headers={}, body=b"", timeout_s=5.0,
        )
    )
    await asyncio.sleep(0.05)
    await sess_small.close("shutdown")
    with pytest.raises(NodeCallError) as exc1:
        await t1
    with pytest.raises(NodeCallError) as exc2:
        await t2
    assert exc1.value.code == "NODE_OFFLINE"
    assert exc2.value.code == "NODE_OFFLINE"

    # P1-NODE-3: JSON > 1 MiB 拒绝，二进制 1.2 MiB 允许
    sess_lim = _ReverseWsSession(
        "n1", ws, session_id="s2", generation=3, instance_id="i", agent_version="1",
        declared_services={"svc": [route_ro]}, max_concurrency=2,
    )
    loop = asyncio.get_running_loop()
    big_bytes = b"a" * (1 * 1024 * 1024 + 64)
    big_b64 = base64.b64encode(big_bytes).decode("ascii")

    f_json = loop.create_future()
    sess_lim._pending["req-json"] = (f_json, "read_only", "r_ro")
    sess_lim.handle_incoming({
        "type": "http_response", "request_id": "req-json", "status": 200,
        "headers": {"content-type": "application/json; charset=utf-8"}, "body_b64": big_b64,
    })
    with pytest.raises(NodeCallError) as ej:
        await f_json
    assert ej.value.code == "RESPONSE_TOO_LARGE"

    f_bin = loop.create_future()
    sess_lim._pending["req-bin"] = (f_bin, "read_only", "r_ro")
    sess_lim.handle_incoming({
        "type": "http_response", "request_id": "req-bin", "status": 200,
        "headers": {"content-type": "application/octet-stream"}, "body_b64": big_b64,
    })
    resp_bin = await f_bin
    assert len(resp_bin.body) == len(big_bytes)


@pytest.mark.asyncio
async def test_p1_guardrails_global_pause_midstream_abort_and_manual_pricing(tmp_path, monkeypatch):
    """P1-GR-1/2/3: 关单供应商不绕过全局熔断；流式产出正文后中断触发严格锁定；缺计价字段不静默归零。"""
    monkeypatch.setattr(settings, "llm_block_pro", False)
    svc = GuardrailService(tmp_path)
    p1 = "https://p1.example/v1"
    p2 = "https://p2.example/v1"

    # P1-GR-3: 缺 output_per_million 拒绝；缺 cached_input_per_million 默认等于 input_per_million
    with pytest.raises(ValueError, match="output_per_million"):
        svc.set_prices([{"provider": p1, "model": "m1", "operation": "chat", "input_per_million": "2"}])
    svc.set_prices([
        {"provider": p1, "model": "m1", "operation": "chat", "input_per_million": "2", "output_per_million": "4"},
        {"provider": p2, "model": "m2", "operation": "chat", "per_request": "1.50"},
    ])
    saved_p1 = next(r for r in svc.snapshot()["prices"] if r["provider"] == p1)
    assert Decimal(saved_p1["cached_input_per_million"]) == Decimal("2")

    # P1-GR-2: 严格模式下流式已输出正文但中途抛错（缺 usage）必须触发锁定
    monkeypatch.setattr(settings, "guardrail_lock_on_unknown_usage", True)
    with pytest.raises(GuardrailBlocked):
        async with svc.request(p1, "m1", "chat") as call:
            call.mark_content_emitted()
            raise RuntimeError("stream interrupted")
    assert svc.is_paused() is True

    # P1-GR-1: 即使关闭 p2 的单供应商费用开关，全局事故暂停期间依然必须阻断 p2
    svc.set_provider_cost_enabled(p2, False)
    with pytest.raises(GuardrailBlocked):
        async with svc.request(p2, "m2", "chat"):
            pytest.fail("provider cost toggle must not bypass global pause")


@pytest.mark.asyncio
async def test_p1_lifecycle_compaction_experience_approval_and_attachment_blobs(tmp_path, monkeypatch):
    """P1-LIFE-1/2/3/4: 遗忘清理压缩指纹、拒绝不存在来源经历、撤证失效待审批、同步删除附件 .bin。"""
    db = DB(tmp_path / "life.db")
    await db.init()
    mem = MemoryStore(db, SimpleNamespace(available=False))
    bus = EventBus()
    approval = ApprovalService(db, bus)
    exp = ExperienceStore(db)
    admin_tok = "batch2-life-admin-tok"
    monkeypatch.setattr(settings, "admin_token", admin_tok)
    try:
        ck = "companion:private:u1"
        now = time.time()
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, ts) VALUES(?,?,?,?,?,?,?)",
            ("m_orig", ck, "user", "帮我删文件", "u1", "Owner", now),
        )
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, ts) VALUES(?,?,?,?,?,?,?)",
            ("m_other", "companion:private:u2", "user", "别人会话", "u2", "Other", now),
        )

        # P1-LIFE-2: 不存在的来源 ID 和跨通道来源 ID 均被拒绝
        gctx = GrowthContext(person_id="p1", channel_key=ck)
        assert await exp.record_action(
            source_key="act:missing", context=gctx, episode_id="", name="t",
            outcome="succeeded", content="x", source_message_ids=["does_not_exist"],
        ) is None
        assert await exp.record_action(
            source_key="act:xchan", context=gctx, episode_id="", name="t",
            outcome="succeeded", content="x", source_message_ids=["m_other"],
        ) is None

        # P1-LIFE-1 & P1-LIFE-3 & P1-LIFE-4: 准备压缩尝试指纹、待审批单与附件磁盘文件
        await db.execute(
            "INSERT INTO memory_generation_attempts(kind, scope, fingerprint, attempted_at) VALUES('compaction',?,?,?)",
            (ck, "fp-stuck", now),
        )
        await db.execute(
            "INSERT INTO compaction_attempt_sources(channel_key, message_id) VALUES(?,?)",
            (ck, "m_orig"),
        )
        ch = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="u1")
        await approval.request(
            "dangerous_tool", {"k": "v"}, ch, "u1", "Owner",
            requester_raw_text="帮我删文件", source_message_ids=["m_orig"],
        )
        pending = await approval.list(status="pending")
        assert len(pending) == 1
        aid = pending[0]["id"]
        assert await db.kv_get(f"approval_raw_text:{aid}") == "帮我删文件"

        att_id = "a" * 32
        blob_path = _attachment_blob_path(db, att_id)
        blob_path.parent.mkdir(parents=True, exist_ok=True)
        blob_path.write_bytes(b"secret-photo-bytes")
        await db.execute(
            "INSERT INTO companion_attachments(id, channel_key, message_id, name, mime, body, byte_count, created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (att_id, ck, "m_orig", "pic.png", "image/png", b"", 18, now),
        )

        # 调用 /api/forget 删除 m_orig
        app = FastAPI()
        app.include_router(create_api_router(WebDeps(db=db, llm=SimpleNamespace(mock=True), settings=settings, memory=mem)))

        def _forget():
            with TestClient(app) as tc:
                r = tc.post(
                    "/api/forget",
                    headers={"Authorization": f"Bearer {admin_tok}"},
                    json={"channel_key": ck, "message_ids": ["m_orig"]},
                )
                assert r.status_code == 200
                return r.json()

        await asyncio.to_thread(_forget)

        # 验证 1: 压缩尝试指纹与来源同步清空
        assert await db.query_one("SELECT 1 FROM memory_generation_attempts WHERE scope=?", (ck,)) is None
        assert await db.query_one("SELECT 1 FROM compaction_attempt_sources WHERE channel_key=?", (ck,)) is None
        # 验证 3: 审批单已失效、approval_raw_text 已删除且无法再批准
        item = await approval.get(aid)
        assert item["status"] == "timeout"
        assert await db.kv_get(f"approval_raw_text:{aid}") is None
        assert await approval.decide(aid, "approve", "admin") is False
        # 验证 4: 附件 .bin 文件已从磁盘删除
        assert not blob_path.exists()
    finally:
        await db.close()
