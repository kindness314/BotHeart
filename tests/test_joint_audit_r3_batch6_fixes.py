"""Round 3 收官 Batch 6（最终 GO 放行门禁：R3-P0-1 / R3-P1-1~7 / R3-P2-1~3）真实行为回归测试。"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from botheart.agent.approval_executor import on_approval_decided
from botheart.core.approval import ApprovalService, invalidate_approvals_for_messages
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.core.nodes import NodeHub
from botheart.guardrails.service import GuardrailService
from botheart.plugins.base import PluginContext
from botheart.plugins.builtin import agenda as agenda_mod
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform

ROOT = Path(__file__).resolve().parent.parent


def test_deploy_sync_parses_cleanly_in_both_ps51_and_pwsh7_and_has_zero_unescaped_local_expansion():
    """R3-P0-1：deploy_sync.ps1 必须同时通过 Windows PowerShell 5.1 与 pwsh 7 解析，且无错误 \\$ 转义。"""
    ps1_path = ROOT / "scripts" / "deploy_sync.ps1"
    src = ps1_path.read_text(encoding="utf-8")
    assert r"\$(" not in src
    assert r'\"' not in src

    parse_cmd = (
        f"$t=$null; $e=$null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{ps1_path}',[ref]$t,[ref]$e)|Out-Null; "
        f"if($e){{$e|ForEach-Object{{Write-Error $_}}; exit 1}}"
    )
    if sys.platform == "win32":
        for shell in ("powershell.exe", "pwsh"):
            proc = subprocess.run([shell, "-NoProfile", "-Command", parse_cmd], capture_output=True, text=True)
            assert proc.returncode == 0, f"{shell} 解析失败: {proc.stderr}"


@pytest.mark.asyncio
async def test_resume_queued_blocks_legacy_sourceless_approval_on_restart(tmp_path):
    """R3-P1-2：重启恢复队列中的历史无来源 queued 审批单不得自动执行，必须原子转 blocked。"""
    db = DB(str(tmp_path / "resume_legacy.db"))
    await db.init()
    try:
        bus = EventBus()
        svc = ApprovalService(db, bus)
        ch = ChatChannel(platform=Platform.CONSOLE, channel_type=ChannelType.PRIVATE, channel_id="owner")
        await svc.request(
            "sandbox_exec",
            {"code": "print(1)"},
            ch,
            "owner",
            "主人",
            requester_is_owner=True,
            source_message_ids=["msg-orig-1"],
        )
        aid = (await db.query("SELECT id FROM approvals WHERE status='pending'"))[0]["id"]
        await db.execute("UPDATE approvals SET status='approved', dispatch_state='queued' WHERE id=?", (aid,))
        # 模拟旧缺陷把 approval_sources 删空但曾绑定过来源
        await db.execute("DELETE FROM kv WHERE key=?", (f"approval_sources:{aid}",))

        emitted: list[dict] = []

        async def _cap(p: dict) -> None:
            emitted.append(p)

        bus.subscribe("approval.decided", _cap)
        await svc.resume_queued(lambda _plat: True, wait=False)
        assert emitted == []
        row = await svc.get(aid)
        assert row["dispatch_state"] == "blocked"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_approval_executor_passes_source_message_ids_on_exception_and_blocks_withdrawal_after_async_pairing(
    tmp_path, monkeypatch
):
    """R3-P1-1 / R3-P2-2：伴侣配对查询期间发生撤证必须拦截工具执行；异常失败经历也携带 source_message_ids。"""
    db = DB(str(tmp_path / "appr_r3.db"))
    await db.init()
    try:
        bus = EventBus()
        svc = ApprovalService(db, bus)
        ch = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id="dev1")
        ck = ch.key()
        src_msg = "msg-comp-1"
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,ts,"
            "platform_msg_id,recalled_at,archived,experience_skip,restored_at,plugin_derived,inbound_phase,origin) "
            "VALUES(?,?,?,?,?,?,?,?,?,0,0,0,0,0,'done','')",
            (src_msg, ck, "user", "执行插件", "dev1", "主人", "[]", time.time(), "pm-c1"),
        )
        await svc.request(
            "notes",
            {"text": "hi"},
            ch,
            "dev1",
            "主人",
            requester_is_owner=True,
            source_message_ids=[src_msg],
        )
        aid = (await db.query("SELECT id FROM approvals WHERE status='pending'"))[0]["id"]
        await db.execute("UPDATE approvals SET status='approved', dispatch_state='claimed' WHERE id=?", (aid,))

        from botheart.identity import companion as comp_mod

        async def _pairing_with_concurrent_withdraw(*args, **kwargs):
            # 模拟伴侣异步查配对期间原消息被撤回
            await invalidate_approvals_for_messages(db, ck, [src_msg])
            return {"platform": "qq", "account": "10001"}

        monkeypatch.setattr(
            comp_mod.CompanionDevices,
            "authorized_pairing_match",
            _pairing_with_concurrent_withdraw,
        )
        invoke_mock = AsyncMock(return_value="SHOULD_NOT_EXECUTE")
        log_action_mock = AsyncMock()
        orch = SimpleNamespace(
            approval=svc,
            db=db,
            plugins=SimpleNamespace(invoke_tool=invoke_mock),
            _log_action=log_action_mock,
            _approval_execution_allowed=AsyncMock(return_value=True),
            _tool_outcome=lambda _r: "succeeded",
        )
        await on_approval_decided(
            orch,
            {
                "id": aid,
                "status": "approved",
                "tool_name": "notes",
                "args": {"text": "hi"},
                "channel_key": ck,
                "requester_id": "dev1",
                "requester_name": "主人",
                "companion_origin": {"device_id": "d1", "paired_platform": "qq", "paired_account": "10001"},
                "source_message_ids": [src_msg],
                "source_withdrawn": False,
            },
        )
        invoke_mock.assert_not_awaited()
        log_action_mock.assert_awaited_once()
        assert log_action_mock.await_args.kwargs.get("source_message_ids") == [src_msg]
        assert (await svc.get(aid))["dispatch_state"] == "blocked"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_guardrails_untracked_provider_call_leaves_no_phantom_in_flight_on_incident(tmp_path):
    """R3-P1-3：关闭单供应商计费的在途请求并发遇全局事故时可被取消，但绝不落库永不结算的幽灵 in_flight。"""
    svc = GuardrailService(tmp_path / "guardrails.sqlite3")
    svc.set_prices([
        {
            "provider": "openai",
            "model": "gpt-4o-mini",
            "operation": "chat",
            "currency": "CNY",
            "input_per_million": "1000000",
            "output_per_million": "1000000",
        }
    ])
    svc.set_provider_cost_enabled("local", False)

    untracked_entered = asyncio.Event()
    untracked_cancelled = asyncio.Event()

    async def run_untracked():
        try:
            async with svc.request("local", "qwen", operation="chat") as _call:
                untracked_entered.set()
                await asyncio.Future()
        except Exception:
            untracked_cancelled.set()

    t = asyncio.create_task(run_untracked())
    await asyncio.wait_for(untracked_entered.wait(), timeout=2.0)

    # 触发 openai 超额事故
    with pytest.raises(Exception):
        async with svc.request("openai", "gpt-4o-mini", operation="chat") as call:
            call.record_usage({"prompt_tokens": 50_000, "completion_tokens": 50_000})

    await asyncio.wait_for(untracked_cancelled.wait(), timeout=2.0)
    await t

    # 检查护栏库中不存在 local 的幽灵 in_flight 记录
    with svc._store.transaction() as conn:
        rows = conn.execute("SELECT payload FROM calls").fetchall()
    in_flight_locals = [
        json.loads(r[0])
        for r in rows
        if json.loads(r[0]).get("provider") == "local" and json.loads(r[0]).get("status") == "in_flight"
    ]
    assert in_flight_locals == []


@pytest.mark.asyncio
async def test_node_hub_welcome_timeout_unblocks_rotate_token(tmp_path, monkeypatch):
    """R3-P1-7：慢客户端 welcome 发送超时必须释放节点锁，不得永久阻塞令牌轮换。"""
    hub = NodeHub(store_path=tmp_path / "nodes.json")
    rec, old_tok = hub.register_node(node_id="slow-welcome", title="Slow", transport_mode="reverse_ws")

    orig_wait_for = asyncio.wait_for

    async def fast_wait_for(aw, timeout=None):
        return await orig_wait_for(aw, timeout=min(timeout or 0.15, 0.15))

    monkeypatch.setattr(asyncio, "wait_for", fast_wait_for)

    class HangingWS:
        async def send_text(self, text: str) -> None:
            await asyncio.Future()

        async def close(self, code: int = 1000, reason: str = "") -> None:
            pass

    with pytest.raises(asyncio.TimeoutError):
        await hub.attach_ws_session(
            rec,
            HangingWS(),
            instance_id="i1",
            agent_version="1.0",
            services_raw=[],
            token=old_tok,
            welcome_limits={"max_concurrency": 2},
        )
    # 锁已释放，rotate_token 立即完成
    new_tok = await orig_wait_for(hub.rotate_token("slow-welcome"), timeout=1.0)
    assert new_tok != old_tok
    await hub.close()


@pytest.mark.asyncio
async def test_private_agenda_rejects_extended_negation_phrases(tmp_path):
    """R3-P2-3：私人日程否定守卫覆盖“不要移除/别把…取消了”等扩展句式。"""
    db = DB(str(tmp_path / "agenda_neg2.db"))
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
        from botheart.config import settings

        old_owner = settings.owner_binding
        settings.owner_binding = "console:owner"
        try:
            for phrase in ("不要移除周会", "别把周会取消了", "不要撤销周会"):
                msg = ChatMessage(
                    id="m1",
                    platform=Platform.CONSOLE,
                    channel=ch,
                    sender_id="owner",
                    sender_name="主人",
                    raw_text=phrase,
                )
                ctx = PluginContext(EventBus(), db, None, None, None)
                ctx.msg = msg
                ctx.channel_key = ck
                res = await agenda_mod.agenda(ctx, "cancel", event_id="ev1")
                assert "error" in res, f"否定句 {phrase!r} 不应被放行取消"
        finally:
            settings.owner_binding = old_owner
    finally:
        await db.close()
