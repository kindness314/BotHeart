"""Round 2 联合审计 Batch 5A（数据与授权止血：P0-1 / P0-2 / P1-15）真实行为回归测试。"""
from __future__ import annotations

import hashlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from botheart.agent.approval_executor import on_approval_decided
from botheart.core.approval import ApprovalService, invalidate_approvals_for_messages
from botheart.core.companion_blobs import (
    attachment_blob_path,
    blob_write_guard,
    read_attachment_blob,
    sweep_orphan_attachment_blobs,
    write_attachment_blob,
)
from botheart.core.db import DB
from botheart.core.bus import EventBus
from botheart.memory.store import MemoryStore
from botheart.schemas.message import ChannelType, ChatChannel, Platform
from botheart.web import create_web_app
from botheart.web.api import WebDeps


@pytest.mark.asyncio
async def test_trash_preserves_companion_blob_and_restore_matches_sha256_then_purge_deletes(tmp_path):
    """P0-1：移入回收站必须保留磁盘伴侣附件原件，恢复后逐字节一致；永久遗忘后彻底删除磁盘原件。"""
    db = DB(str(tmp_path / "trash_att.db"))
    await db.init()
    try:
        ck = "companion:private:u1"
        msg_id = "msg-att-1"
        att_id = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        payload = b"BotHeart-Companion-Binary-Payload-2026" * 64
        expected_sha = hashlib.sha256(payload).hexdigest()

        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,"
            "platform_msg_id,recalled_at,archived,experience_skip,restored_at,plugin_derived,inbound_phase,origin) "
            "VALUES(?,?,?,?,?,?,?,?,?,0,0,0,0,0,'done','')",
            (msg_id, ck, "user", "看附件", "u1", "主人", "[]", time.time(), "pm-1"),
        )
        write_attachment_blob(db, att_id, payload)
        await db.execute(
            "INSERT INTO companion_attachments(id,channel_key,message_id,name,mime,body,byte_count,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (att_id, ck, msg_id, "photo.png", "image/png", b"", len(payload), time.time()),
        )

        blob_path = attachment_blob_path(db, att_id)
        assert blob_path.is_file()

        from botheart.config import settings

        old_tok = settings.admin_token
        settings.admin_token = "batch5a-tok"
        try:
            mem = MemoryStore(db, None)
            deps = WebDeps(db=db, llm=None, memory=mem, settings=settings)
            app = create_web_app(deps)
            client = TestClient(app)
            headers = {"Authorization": "Bearer batch5a-tok"}

            # 1. 移入回收站（retain=True）：数据库与磁盘原件均必须保留
            r_trash = client.post(
                "/api/message-trash",
                json={"channel_key": ck, "message_ids": [msg_id]},
                headers=headers,
            )
            assert r_trash.status_code == 200
            assert blob_path.is_file(), "移入回收站不得删除磁盘伴侣附件原件"
            row_after_trash = await db.query_one("SELECT id, body FROM companion_attachments WHERE id=?", (att_id,))
            assert row_after_trash is not None

            # 2. 从回收站恢复消息：读取附件必须与原始 SHA-256 逐字节一致
            r_restore = client.post(
                "/api/message-trash/restore",
                json={"channel_key": ck, "message_ids": [msg_id]},
                headers=headers,
            )
            assert r_restore.status_code == 200
            restored_bytes = read_attachment_blob(db, att_id, row_after_trash["body"])
            assert restored_bytes is not None
            assert hashlib.sha256(restored_bytes).hexdigest() == expected_sha

            # 3. 再次移入回收站后，通过 /api/forget 永久清除：DB 与磁盘原件均须彻底清理
            assert client.post(
                "/api/message-trash",
                json={"channel_key": ck, "message_ids": [msg_id]},
                headers=headers,
            ).status_code == 200
            assert blob_path.is_file()

            r_purge = client.post(
                "/api/forget",
                json={"channel_key": ck, "message_ids": [msg_id]},
                headers=headers,
            )
            assert r_purge.status_code == 200
            assert await db.query_one("SELECT id FROM companion_attachments WHERE id=?", (att_id,)) is None
            assert not blob_path.exists(), "永久遗忘已入回收站的消息后必须清理磁盘伴侣附件原件"
        finally:
            settings.admin_token = old_tok
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_invalidate_blocks_approved_queued_and_in_flight_claimed_approvals(tmp_path):
    """P0-2：撤证必须阻断 approved/queued 与 claimed 审批单，绝不因删除来源退化为无来源执行。"""
    db = DB(str(tmp_path / "approval_withdraw.db"))
    await db.init()
    try:
        bus = EventBus()
        svc = ApprovalService(db, bus)
        ch = ChatChannel(platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="owner")
        ck = ch.key()
        src_msg = "msg-src-1"
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,"
            "platform_msg_id,recalled_at,archived,experience_skip,restored_at,plugin_derived,inbound_phase,origin) "
            "VALUES(?,?,?,?,?,?,?,?,?,0,0,0,0,0,'done','')",
            (src_msg, ck, "user", "帮我跑个脚本", "owner", "主人", "[]", time.time(), "pm-s1"),
        )

        # 场景 A：已批准且处于 queued 状态 -> 撤回原消息 -> 必须原子转入 blocked，派发时零副作用
        await svc.request(
            "sandbox_exec",
            {"code": "print(1)"},
            ch,
            "owner",
            "主人",
            requester_is_owner=True,
            source_message_ids=[src_msg],
        )
        pending = await db.query("SELECT id FROM approvals WHERE status='pending'")
        aid_q = pending[0]["id"]
        await db.execute(
            "UPDATE approvals SET status='approved', dispatch_state='queued' WHERE id=?",
            (aid_q,),
        )
        inv = await invalidate_approvals_for_messages(db, ck, [src_msg])
        assert aid_q in inv
        row_q = await svc.get(aid_q)
        assert row_q["dispatch_state"] == "blocked"
        assert await db.kv_get(f"approval_withdrawn:{aid_q}") == "1"

        emitted: list[dict] = []

        async def _capture(p: dict) -> None:
            emitted.append(p)

        bus.subscribe("approval.decided", _capture)
        await svc._dispatch_approved(aid_q)
        assert emitted == [], "已被撤证阻断的 queued 审批单不得再次派发"

        # 场景 B：已处于 claimed 在途态 -> 并发撤证 -> on_approval_decided 必须拦截，工具零执行
        src_msg2 = "msg-src-2"
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,"
            "platform_msg_id,recalled_at,archived,experience_skip,restored_at,plugin_derived,inbound_phase,origin) "
            "VALUES(?,?,?,?,?,?,?,?,?,0,0,0,0,0,'done','')",
            (src_msg2, ck, "user", "再跑一次", "owner", "主人", "[]", time.time(), "pm-s2"),
        )
        await svc.request(
            "sandbox_exec",
            {"code": "print(2)"},
            ch,
            "owner",
            "主人",
            requester_is_owner=True,
            source_message_ids=[src_msg2],
        )
        aid_c = (await db.query("SELECT id FROM approvals WHERE status='pending'"))[0]["id"]
        await db.execute(
            "UPDATE approvals SET status='approved', dispatch_state='claimed' WHERE id=?",
            (aid_c,),
        )
        await invalidate_approvals_for_messages(db, ck, [src_msg2])

        sandbox_mock = SimpleNamespace(run_offline_with_files=AsyncMock(return_value=("SHOULD_NOT_RUN", [])))
        orch = SimpleNamespace(
            approval=svc,
            db=db,
            sandbox=sandbox_mock,
            _log_action=AsyncMock(),
            _approval_execution_allowed=AsyncMock(return_value=True),
            _sandbox_capability_error=lambda _name: None,
        )
        # 故意模拟 payload 中 source_message_ids 为空、仅靠撤证墓碑拦截的最恶劣场景
        await on_approval_decided(
            orch,
            {
                "id": aid_c,
                "status": "approved",
                "tool_name": "sandbox_exec",
                "args": {"code": "print(2)"},
                "channel_key": ck,
                "source_message_ids": [],
                "source_withdrawn": False,
            },
        )
        sandbox_mock.run_offline_with_files.assert_not_awaited()
        row_c = await svc.get(aid_c)
        assert row_c["dispatch_state"] == "blocked"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_orphan_blob_sweep_protects_in_flight_and_fresh_uploads(tmp_path):
    """P1-15：孤儿扫描必须跳过在写保护与未满最小年龄的新落盘附件，避免并发误删。"""
    db = DB(str(tmp_path / "sweep_guard.db"))
    await db.init()
    try:
        aid_inflight = "11111111111111111111111111111111"
        aid_fresh = "22222222222222222222222222222222"
        write_attachment_blob(db, aid_inflight, b"inflight-bytes")
        write_attachment_blob(db, aid_fresh, b"fresh-bytes")

        with blob_write_guard(aid_inflight):
            # 即使 min_age_seconds=0，在写保护中的附件也绝不被扫删
            removed = await sweep_orphan_attachment_blobs(db, min_age_seconds=0.0)
            assert removed == 1
            assert attachment_blob_path(db, aid_inflight).is_file()
            assert not attachment_blob_path(db, aid_fresh).exists()

        # 默认 min_age_seconds=60.0 下，刚写入的新文件不被运行期扫描误删
        assert await sweep_orphan_attachment_blobs(db, min_age_seconds=60.0) == 0
        assert attachment_blob_path(db, aid_inflight).is_file()

        # 启动期 min_age_seconds=0.0 离开在写保护后，真实孤儿会被回收
        assert await sweep_orphan_attachment_blobs(db, min_age_seconds=0.0) == 1
        assert not attachment_blob_path(db, aid_inflight).exists()
    finally:
        await db.close()
