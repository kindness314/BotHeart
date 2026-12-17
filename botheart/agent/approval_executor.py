"""审批决策执行、授权复核与结果回执模块（从 agent/orchestrator.py 按职责拆出）。"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from botheart.config import settings
from botheart.core.approval import _sanitize_preview_text, approval_args_preview
from botheart.core.outbound_history import record_feature_message
from botheart.guardrails import GuardrailBlocked
from botheart.identity.companion import CompanionDevices
from botheart.memory.experience import redact_secrets
from botheart.sandbox.readonly_shell import parse_public_shell
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform, text_segment

log = logging.getLogger(__name__)


async def approval_execution_allowed(
    orch: Any, channel: ChatChannel, *, companion_origin: dict | None = None
) -> bool:
    """审批执行授权严格绑定原发起设备与原 QQ 绑定，缺失来源或设备撤销直接拒绝。"""
    if channel.platform == Platform.COMPANION:
        if not isinstance(companion_origin, dict):
            return False
        device_id = str(companion_origin.get("device_id") or "").strip()
        paired_platform = str(companion_origin.get("paired_platform") or "").strip()
        paired_account = str(companion_origin.get("paired_account") or "").strip()
        if not device_id or not paired_platform or not paired_account:
            return False
        return (
            await CompanionDevices(orch.db).authorized_pairing_match(
                channel.channel_id,
                paired_platform,
                paired_account,
                device_id=device_id,
            )
            is not None
        )
    return channel.platform == Platform.CONSOLE or await orch.db.kv_get(channel.key()) == "0"


async def approval_source_allowed(
    orch: Any, channel: ChatChannel, *, companion_origin: dict | None = None
) -> bool:
    """兼容结果投递（通道级）与外部调用；执行授权请使用 approval_execution_allowed。"""
    if companion_origin is not None:
        return await orch._approval_execution_allowed(channel, companion_origin=companion_origin)
    if channel.platform == Platform.COMPANION:
        return await CompanionDevices(orch.db).has_authorized_channel(channel.channel_id)
    return channel.platform == Platform.CONSOLE or await orch.db.kv_get(channel.key()) == "0"


async def on_approval_decided(orch: Any, payload: dict) -> None:
    """审批决定：拒绝登记 denied；通过后再执行，并按真实结果登记 succeeded/failed。"""
    status = payload.get("status")
    tool_name = payload.get("tool_name")
    channel_key = payload.get("channel_key")
    args = payload.get("args") or {}
    if orch.approval is None or not channel_key or not tool_name:
        return
    approval_id = payload.get("id")
    if not approval_id:
        return
    if hasattr(orch.approval, "get"):
        db_item = await orch.approval.get(approval_id)
        if (
            not isinstance(db_item, dict)
            or db_item.get("tool_name") != tool_name
            or db_item.get("channel_key") != channel_key
            or db_item.get("status") != status
            or (status == "approved" and db_item.get("dispatch_state") != "claimed")
        ):
            log.warning("拒绝未通过数据库核验的审批决策事件: id=%s tool=%s", approval_id, tool_name)
            return
    action_key = f"approval:{approval_id}"
    try:
        platform_s, ctype_s, cid = channel_key.split(":", 2)
        channel = ChatChannel(
            platform=Platform(platform_s),
            channel_type=ChannelType(ctype_s),
            channel_id=cid,
        )
    except ValueError:
        return

    async def finish(text: str, *, blocked: bool = False) -> None:
        await orch.approval.complete_decision(approval_id, channel_key, redact_secrets(text), blocked=blocked)

    source_msg_ids = [str(mid) for mid in (payload.get("source_message_ids") or []) if mid]

    if status in ("rejected", "timeout"):
        notice = "主人拒绝了这次操作，未执行。" if status == "rejected" else "审批已超时，未执行。"
        await orch._log_action(
            source_key=action_key,
            name=tool_name,
            outcome="denied",
            detail=notice,
            channel_key=channel_key,
            source_message_ids=source_msg_ids,
        )
        await finish(notice)
        return
    if status != "approved":
        return

    async def _source_is_withdrawn() -> bool:
        if payload.get("source_withdrawn"):
            return True
        if (await orch.db.kv_get(f"approval_withdrawn:{approval_id}")) == "1":
            return True
        if source_msg_ids:
            s_ph = ",".join("?" for _ in source_msg_ids)
            s_alive = await orch.db.query(
                f"SELECT id FROM messages WHERE id IN ({s_ph})"
                " AND COALESCE(recalled_at,0)=0 AND COALESCE(restored_at,0)=0",
                tuple(source_msg_ids),
            )
            if len(s_alive) != len(source_msg_ids):
                return True
        return False

    if await _source_is_withdrawn():
        notice = "主人批准了，但触发该请求的原始消息已撤回或删除，未执行。"
        await orch._log_action(
            source_key=action_key,
            name=tool_name,
            outcome="denied",
            detail=notice,
            channel_key=channel_key,
            source_message_ids=source_msg_ids,
        )
        await finish(notice, blocked=True)
        return
    companion_origin = payload.get("companion_origin") if isinstance(payload.get("companion_origin"), dict) else None
    if not await orch._approval_execution_allowed(channel, companion_origin=companion_origin):
        reason = "来源 App 授权信息缺失或原设备已失效，请重新发起" if channel.platform == Platform.COMPANION else "来源会话已停用"
        notice = f"主人批准了，但{reason}，未执行。"
        await orch._log_action(
            source_key=action_key, name=tool_name, outcome="denied", detail=notice, channel_key=channel_key
        )
        await finish(notice, blocked=True)
        return
    if tool_name in ("sandbox_exec", "sandbox_shell", "sandbox_download"):
        capability_error = orch._sandbox_capability_error(tool_name)
        if capability_error:
            await orch._log_action(
                source_key=action_key,
                name=tool_name,
                outcome="denied",
                detail=capability_error,
                channel_key=channel_key,
            )
            await finish(f"主人批准了，但这个操作执行不了：{capability_error}")
            return
    # 执行不可逆副作用前二次复核撤证墓碑（拦截 claimed 窗口内并发撤回）
    if await _source_is_withdrawn():
        notice = "主人批准了，但触发该请求的原始消息已撤回或删除，未执行。"
        await orch._log_action(
            source_key=action_key, name=tool_name, outcome="denied", detail=notice, channel_key=channel_key
        )
        await finish(notice, blocked=True)
        return
    try:
        if tool_name in ("sandbox_exec", "sandbox_shell", "sandbox_download"):
            if tool_name == "sandbox_shell":
                allow_network = args.get("network") is not False
                plan = parse_public_shell(args.get("commands", "")) if allow_network else None
                if plan is not None:
                    result, files = await orch._run_readonly_shell(plan), []
                else:
                    result, files = await orch.sandbox.run_shell_with_files(
                        args.get("commands", ""),
                        network=allow_network,
                    )
            elif tool_name == "sandbox_download":
                result, files = await orch._run_sandbox_download(args)
            else:
                result, files = await orch.sandbox.run_offline_with_files(args.get("code", ""))
            if files:
                delivery = await orch._send_sandbox_files(channel, files)
                result += "\n附件交付：\n" + delivery
        else:
            requester = None
            if payload.get("requester_id"):
                paired_qq = None
                origin_device_id = ""
                if channel.platform == Platform.COMPANION:
                    origin_device_id = str((companion_origin or {}).get("device_id") or "")
                    pairing = await CompanionDevices(orch.db).authorized_pairing_match(
                        channel.channel_id,
                        str((companion_origin or {}).get("paired_platform") or ""),
                        str((companion_origin or {}).get("paired_account") or ""),
                        device_id=origin_device_id,
                    )
                    if pairing is None:
                        notice = "主人批准了，但来源 App 原设备已失效，未执行。"
                        await orch._log_action(
                            source_key=action_key, name=tool_name, outcome="denied", detail=notice, channel_key=channel_key
                        )
                        await finish(notice, blocked=True)
                        return
                    paired_qq = ChatChannel(
                        platform=Platform(pairing["platform"]),
                        channel_type=ChannelType.PRIVATE,
                        channel_id=pairing["account"],
                    )
                raw_req_text = str(payload.get("requester_raw_text") or "")
                requester = ChatMessage(
                    platform=channel.platform,
                    channel=channel,
                    sender_id=payload["requester_id"],
                    sender_name=payload.get("requester_name") or "",
                    raw_text=raw_req_text,
                    paired_qq=paired_qq,
                    companion_device_id=origin_device_id,
                )
            # 伴侣配对查询等异步步骤完成后、实际调用插件工具前最终复核撤证状态（R3-P1-1）
            if await _source_is_withdrawn():
                notice = "主人批准了，但触发该请求的原始消息已撤回或删除，未执行。"
                await orch._log_action(
                    source_key=action_key,
                    name=tool_name,
                    outcome="denied",
                    detail=notice,
                    channel_key=channel_key,
                    source_message_ids=source_msg_ids,
                )
                await finish(notice, blocked=True)
                return
            result = await orch.plugins.invoke_tool(
                tool_name, json.dumps(args, ensure_ascii=False), msg=requester, channel_key=channel_key
            )
        outcome = orch._tool_outcome(result) if result else "succeeded"
        await orch._log_action(
            source_key=action_key,
            name=tool_name,
            outcome=outcome,
            detail=result,
            channel_key=channel_key,
            source_message_ids=source_msg_ids,
        )
        text = f"主人批准了，操作已执行：\n{result}" if outcome == "succeeded" else f"主人批准了，但执行未成功：\n{result}"
    except GuardrailBlocked as exc:
        await orch._log_action(
            source_key=action_key,
            name=tool_name,
            outcome="denied",
            detail=str(exc),
            channel_key=channel_key,
            source_message_ids=source_msg_ids,
        )
        text = f"对外 API 请求已暂停：{exc}。请在管理面板的禁令页处理。"
    except Exception as exc:
        await orch._log_action(
            source_key=action_key,
            name=tool_name,
            outcome="failed",
            detail=f"{type(exc).__name__}: {exc}",
            channel_key=channel_key,
            source_message_ids=source_msg_ids,
        )
        text = f"主人批准了，但我执行失败了：{exc}"
    await finish(text)


async def send_approval_result(orch: Any, channel: ChatChannel, text: str, receipt_fn: Any) -> str:
    if channel.platform == Platform.COMPANION:
        async with orch.db.transaction():
            if not await orch._approval_source_allowed(channel):
                return "queued"
            await record_feature_message(orch.db, channel, text, [text_segment(text)], "", origin="approval")
        return "sent"
    adapter = orch.adapters.get(channel.platform)
    if adapter is None or not getattr(adapter, "connected", True) or not await orch._approval_source_allowed(channel):
        return "queued"
    response = await adapter.send(channel, [text_segment(text)])
    if getattr(response, "delivery_offline", False):
        return "queued"
    confirmed = receipt_fn(response, channel)
    if not confirmed:
        return "unknown"
    await record_feature_message(
        orch.db, channel, confirmed, response.segments, response.group_msg_id, origin="approval"
    )
    return "sent" if confirmed == text.strip() else "unknown"


async def on_approval_requested(orch: Any, payload: dict, receipt_fn: Any) -> None:
    targets = []
    for platform_s, ext_id in settings.owner_bindings():
        try:
            platform = Platform(platform_s)
        except ValueError:
            continue
        adapter = orch.adapters.get(platform)
        if adapter:
            targets.append(
                (
                    adapter,
                    ChatChannel(platform=platform, channel_type=ChannelType.PRIVATE, channel_id=ext_id),
                )
            )
    if not targets:
        return
    preview, oversized = approval_args_preview(payload.get("args") or {})
    aid = payload.get("id")
    req_ch = str(payload.get("channel_key") or "")
    is_group_origin = ":group:" in req_ch
    if oversized:
        actions = f"/拒绝 {aid}"
    elif is_group_origin:
        actions = f"「审核通过 {aid}」或 /拒绝 {aid}（建议携带审批号以避免误批）。"
    else:
        actions = f"「审核通过 {aid}」或 /拒绝 {aid}。只有一项待审时可直接说「审核通过」。"
    raw_who = str(payload.get("requester_name") or payload.get("requester_id") or "")
    safe_who = _sanitize_preview_text(
        orch._speaker_label(raw_who) if hasattr(orch, "_speaker_label") else re.sub(r"[\r\n\t]+", " ", raw_who)[:64]
    )
    safe_reason = _sanitize_preview_text(re.sub(r"[\r\n\t]+", " ", str(payload.get("reason") or ""))[:160])
    text = (
        f"🔔 审批请求 {payload.get('id')}\n"
        f"工具: {payload.get('tool_name')}\n"
        + (f"原因: {safe_reason}\n" if safe_reason else "")
        + f"来自: {safe_who}({req_ch})\n"
        f"{preview}\n"
        f"私聊回复 {actions}"
    )
    for adapter, channel in targets:
        try:
            response = await adapter.send(channel, [text_segment(text)])
            if receipt_fn(response, channel) == text.strip():
                payload["notified"] = True
        except Exception:
            log.warning("审批通知发送失败: %s -> %s", payload.get("id"), channel.key(), exc_info=True)
