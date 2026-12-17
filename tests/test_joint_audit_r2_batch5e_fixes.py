"""Round 2 联合审计 Batch 5E（安全语义与关键 P2 收口）真实行为回归测试。"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from botheart.agent.approval_executor import on_approval_decided
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.core.approval import ApprovalService
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.guardrails.service import _prices
from botheart.plugins.base import PluginContext
from botheart.plugins.builtin import agenda as agenda_mod
from botheart.plugins.builtin import tasks as tasks_mod
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform


@pytest.mark.asyncio
async def test_approval_executor_respects_offline_shell_and_links_action_sources(tmp_path):
    """P1-11：审批执行 offline sandbox_shell 不走公网只读解析，且将 source_message_ids 传给 _log_action。"""
    db = DB(str(tmp_path / "appr_sem.db"))
    await db.init()
    try:
        bus = EventBus()
        svc = ApprovalService(db, bus)
        ch = ChatChannel(platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="owner")
        ck = ch.key()
        src_msg = "msg-live-1"
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,"
            "platform_msg_id,recalled_at,archived,experience_skip,restored_at,plugin_derived,inbound_phase,origin) "
            "VALUES(?,?,?,?,?,?,?,?,?,0,0,0,0,0,'done','')",
            (src_msg, ck, "user", "执行离线命令", "owner", "主人", "[]", time.time(), "pm-l1"),
        )
        await svc.request(
            "sandbox_shell",
            {"commands": "curl -s https://example.com", "network": False},
            ch,
            "owner",
            "主人",
            requester_is_owner=True,
            source_message_ids=[src_msg],
        )
        aid = (await db.query("SELECT id FROM approvals WHERE status='pending'"))[0]["id"]
        await db.execute(
            "UPDATE approvals SET status='approved', dispatch_state='claimed' WHERE id=?",
            (aid,),
        )

        readonly_mock = AsyncMock(return_value="SHOULD_NOT_USE_PUBLIC_READONLY")
        shell_mock = AsyncMock(return_value=("offline-ok", []))
        log_action_mock = AsyncMock()
        orch = SimpleNamespace(
            approval=svc,
            db=db,
            sandbox=SimpleNamespace(run_shell_with_files=shell_mock),
            _run_readonly_shell=readonly_mock,
            _log_action=log_action_mock,
            _approval_execution_allowed=AsyncMock(return_value=True),
            _sandbox_capability_error=lambda _name: None,
            _tool_outcome=lambda _res: "succeeded",
        )
        await on_approval_decided(
            orch,
            {
                "id": aid,
                "status": "approved",
                "tool_name": "sandbox_shell",
                "args": {"commands": "curl -s https://example.com", "network": False},
                "channel_key": ck,
                "source_message_ids": [src_msg],
                "source_withdrawn": False,
            },
        )
        readonly_mock.assert_not_awaited()
        shell_mock.assert_awaited_once_with("curl -s https://example.com", network=False)
        log_action_mock.assert_awaited_once()
        assert log_action_mock.await_args.kwargs.get("source_message_ids") == [src_msg]
    finally:
        await db.close()


def test_guardrails_vision_pricing_requires_input_and_output_rates():
    """P1-12：vision 人工定价缺失 input/output 单价必须显式报错，禁止静默按零计费。"""
    with pytest.raises(ValueError, match="vision token 计价"):
        _prices([{"provider": "openai", "model": "gpt-4o-mini", "operation": "vision", "currency": "CNY"}])
    with pytest.raises(ValueError, match="vision token 计价"):
        _prices([
            {
                "provider": "openai",
                "model": "gpt-4o-mini",
                "operation": "vision",
                "currency": "CNY",
                "input_per_million": "1.0",
            }
        ])
    valid = _prices([
        {
            "provider": "openai",
            "model": "gpt-4o-mini",
            "operation": "vision",
            "currency": "CNY",
            "input_per_million": "1.0",
            "output_per_million": "2.0",
        }
    ])
    assert valid[0]["input_per_million"] == "1.0"
    assert valid[0]["output_per_million"] == "2.0"


def test_pending_recalls_isolated_by_channel_key():
    """P1-13：_pending_recalls 必须按 (channel_key, platform_id) 隔离，避免跨会话误撤。"""
    orch = object.__new__(AgentOrchestrator)
    orch._pending_recalls = {}
    orch._pending_recalls[("qq:private:u1", "mid-999")] = time.monotonic()

    assert orch._is_pending_recalled("qq:private:u1", "mid-999") is True
    assert orch._is_pending_recalled("qq:group:g2", "mid-999") is False


@pytest.mark.asyncio
async def test_private_agenda_cancel_rejects_negation_phrase(tmp_path):
    """P1-14：普通私人日程必须拦截“不要取消/别删/不要改”等否定表达，禁止误执行。"""
    db = DB(str(tmp_path / "agenda_neg.db"))
    await db.init()
    try:
        ch = ChatChannel(platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="owner")
        ck = ch.key()
        state = {
            "events": {
                "ev1": {
                    "id": "ev1",
                    "title": "周会",
                    "starts_at": "2099-01-01T10:00:00+08:00",
                    "minutes": 15,
                    "source": "personal",
                }
            },
            "pending": {},
        }
        await db.kv_set(f"agenda:personal:{ck}", json.dumps(state, ensure_ascii=False))
        msg = ChatMessage(
            id="m1",
            platform=Platform.CONSOLE,
            channel=ch,
            sender_id="owner",
            sender_name="主人",
            raw_text="不要取消周会，照常开",
        )
        ctx = PluginContext(EventBus(), db, None, None, None)
        ctx.msg = msg
        ctx.channel_key = ck
        from botheart.config import settings

        old_owner = settings.owner_binding
        settings.owner_binding = "console:owner"
        try:
            res = await agenda_mod.agenda(ctx, "cancel", event_id="ev1")
            assert "error" in res
            saved = json.loads(await db.kv_get(f"agenda:personal:{ck}"))
            assert not saved["events"]["ev1"].get("cancelled")
        finally:
            settings.owner_binding = old_owner
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_task_create_failures_have_failed_prefix_for_tool_outcome(tmp_path):
    """P2-01：task_create 所有失败返回必须带操作失败前缀，供 _tool_outcome 准确记为 failed。"""
    db = DB(str(tmp_path / "tasks_fail.db"))
    await db.init()
    try:
        ctx = PluginContext(EventBus(), db, None, None, None)
        ctx.msg = None
        reply = await tasks_mod.tool_create(ctx, title="测试任务")
        assert reply.startswith("操作失败：")
        assert AgentOrchestrator._tool_outcome(reply) == "failed"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_in_memory_db_transaction_reuses_initialized_connection():
    """P2-02：:memory: 模式下 DB.transaction() 必须复用已初始化连接，能正常读写表结构。"""
    db = DB(":memory:")
    await db.init()
    try:
        async with db.transaction():
            await db.kv_set("mem_tx_key", "ok")
        assert await db.kv_get("mem_tx_key") == "ok"
    finally:
        await db.close()
