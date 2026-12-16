"""AnyRouter 每日自动签到监控与 QQ 提醒插件（执行在 Fedora，提醒发往主人 QQ 私聊）。"""
from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import datetime
from typing import Any

from botheart.anyrouter_checkin import SHANGHAI_TZ
from botheart.anyrouter_relay import request_anyrouter
from botheart.config import settings
from botheart.guardrails import GuardrailBlocked
from botheart.logging import get_logger
from botheart.plugins.base import (
    BotPlugin,
    PluginContext,
    PluginSendError,
    StopProcessing,
    is_owner_private_or_paired,
)
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform

log = get_logger(__name__)

plugin = BotPlugin(
    name="anyrouter_checkin",
    description="AnyRouter Fedora 自动签到状态与 QQ 提醒",
    version="1.0",
    author="BotHeart",
)

_NOTIFY_PLATFORMS = (Platform.QQ.value, Platform.QQBOT.value, Platform.WEIXIN.value)
_SUCCESS_STATUSES = frozenset({"checked_in", "already_checked_in"})
_KV_NOTIFIED_DATE = "anyrouter:notified_date"
_KV_NOTIFIED_PROBLEM = "anyrouter:notified_problem"

_task: asyncio.Task | None = None
_run_lock = asyncio.Lock()


def _owner_channel() -> ChatChannel | None:
    raw = (settings.anyrouter_owner_channel or "").strip()
    parts = raw.split(":", 2)
    if len(parts) == 3 and parts[0] in _NOTIFY_PLATFORMS and parts[1] == "private" and parts[2]:
        return ChatChannel(platform=Platform(parts[0]), channel_type=ChannelType.PRIVATE, channel_id=parts[2])
    return None


def _is_configured() -> bool:
    return bool(_owner_channel() and settings.anyrouter_relay_socket and settings.anyrouter_relay_token)


def _due_for_today(now: float | None = None) -> tuple[str, bool]:
    ts = time.time() if now is None else now
    local = datetime.fromtimestamp(ts, SHANGHAI_TZ)
    today = local.date().isoformat()
    raw_clock = (settings.anyrouter_checkin_time or "08:30").strip()
    try:
        target = datetime.strptime(raw_clock, "%H:%M").time()
    except ValueError:
        target = datetime.strptime("08:30", "%H:%M").time()
    return today, local.time() >= target


async def _authorized(ctx: PluginContext, msg: ChatMessage) -> bool:
    return await is_owner_private_or_paired(ctx, msg, settings.anyrouter_owner_channel)


def format_checkin_notice(result: dict[str, Any]) -> str:
    status = str(result.get("status") or "unavailable")
    date_str = str(result.get("date") or "")
    msg = str(result.get("message") or "").strip()
    quota = str(result.get("quota_text") or "").strip()
    suffix = f"（{quota}）" if quota else ""
    if status == "checked_in":
        return f"✅ AnyRouter 签到成功（{date_str}）：{msg or '今日已签到'}{suffix}"
    if status == "already_checked_in":
        return f"✅ AnyRouter 今日已签到（{date_str}）：{msg or '无需重复签到'}{suffix}"
    if status == "login_required":
        return f"⚠️ AnyRouter 签到需要重新登录：{msg or '会话已失效，请在 Fedora 浏览器重新登录。'}"
    if status == "challenge_required":
        return f"⚠️ AnyRouter 签到触发验证挑战：{msg or '需人工在 Fedora 浏览器处理，系统不会自动绕过验证。'}"
    if status == "unavailable":
        return f"⚠️ AnyRouter 签到暂不可用：{msg or '无法连接 Fedora 签到中继或专用 Chrome。'}"
    if status == "idle":
        return "AnyRouter 尚无签到记录。"
    return f"⚠️ AnyRouter 签到异常：{msg or status}"


async def _bg_channel_allowed(ctx: PluginContext, channel: ChatChannel) -> bool:
    """后台签到提醒前严格（fail-closed）复核最新拥有者绑定与会话总开关（R2-06）。"""
    db = getattr(ctx, "db", None)
    if db is None:
        return False
    if await db.kv_get(channel.key()) != "0":
        return False
    send_perm = getattr(ctx, "send_permission", None)
    if callable(send_perm) and not send_perm(channel):
        return False
    actor = ChatMessage(
        platform=channel.platform,
        channel=channel,
        sender_id=channel.channel_id,
        sender_name="",
    )
    if getattr(ctx, "is_owner_fn", None) is not None:
        return bool(await ctx.is_owner(actor))
    if not isinstance(ctx, PluginContext) and callable(getattr(ctx, "is_owner", None)):
        return bool(await ctx.is_owner(actor))
    row = await db.query_one(
        "SELECT is_owner FROM bindings WHERE platform=? AND external_id=? LIMIT 1",
        (channel.platform.value, channel.channel_id),
    )
    return bool(row and row.get("is_owner"))


async def poll_once(ctx: PluginContext, *, now: float | None = None) -> dict[str, Any]:
    """到点后经 Fedora 私有中继触发/核对当日签到，并按成功或异常发送去重 QQ 提醒。"""
    if not _is_configured():
        return {"status": "unconfigured"}
    channel = _owner_channel()
    if channel is None:
        return {"status": "unconfigured"}
    if not await _bg_channel_allowed(ctx, channel):
        return {"status": "unauthorized"}
    today, is_due = _due_for_today(now)
    if not is_due:
        return {"status": "waiting", "date": today}

    async with _run_lock:
        if (await ctx.db.kv_get(_KV_NOTIFIED_DATE)) == today:
            return {"status": "already_notified", "date": today}
        result = await request_anyrouter(settings.anyrouter_relay_socket, settings.anyrouter_relay_token, "run")
        status = str(result.get("status") or "unavailable")

        if status in _SUCCESS_STATUSES:
            result_date = str(result.get("date") or today)
            if result_date != today:
                return result
            if not await _bg_channel_allowed(ctx, channel):
                return {"status": "unauthorized"}
            try:
                await ctx.send_text(channel, format_checkin_notice(result))
            except GuardrailBlocked:
                raise
            except Exception:
                log.exception("AnyRouter 签到成功通知发送失败")
                return result
            await ctx.db.kv_set(_KV_NOTIFIED_DATE, today)
            await ctx.db.kv_set(_KV_NOTIFIED_PROBLEM, "")
            return result

        if status == "unavailable":
            return result
        problem_key = f"{today}:{status}"
        if (await ctx.db.kv_get(_KV_NOTIFIED_PROBLEM)) != problem_key:
            if not await _bg_channel_allowed(ctx, channel):
                return {"status": "unauthorized"}
            try:
                await ctx.send_text(channel, format_checkin_notice(result))
            except GuardrailBlocked:
                raise
            except Exception:
                log.exception("AnyRouter 签到异常通知发送失败: status=%s", status)
                return result
            await ctx.db.kv_set(_KV_NOTIFIED_PROBLEM, problem_key)
        return result


async def _loop(ctx: PluginContext) -> None:
    await asyncio.sleep(5)
    while True:
        try:
            await poll_once(ctx)
        except asyncio.CancelledError:
            raise
        except GuardrailBlocked as exc:
            log.info("AnyRouter 签到轮询已暂停：%s", exc)
        except Exception:
            log.exception("AnyRouter 签到轮询异常")
        await asyncio.sleep(max(60, int(settings.anyrouter_poll_min) * 60))


@plugin.command("anyrouter", aliases=("签到",), description="查看或触发 AnyRouter 每日签到", permission="owner")
async def cmd_anyrouter(ctx: PluginContext, msg: ChatMessage, args: str) -> None:
    if not await _authorized(ctx, msg):
        return
    if not _is_configured():
        reply = "AnyRouter 自动签到未配置。"
    else:
        arg = (args or "").strip().lower()
        if arg in ("run", "check", "now", "立即", "签到"):
            async with _run_lock:
                result = await request_anyrouter(settings.anyrouter_relay_socket, settings.anyrouter_relay_token, "run")
                today, _ = _due_for_today()
                if str(result.get("status") or "") in _SUCCESS_STATUSES and str(result.get("date") or "") == today:
                    await ctx.db.kv_set(_KV_NOTIFIED_DATE, today)
                    await ctx.db.kv_set(_KV_NOTIFIED_PROBLEM, "")
        elif arg in ("force", "强制"):
            async with _run_lock:
                result = await request_anyrouter(settings.anyrouter_relay_socket, settings.anyrouter_relay_token, "force")
                today, _ = _due_for_today()
                if str(result.get("status") or "") in _SUCCESS_STATUSES and str(result.get("date") or "") == today:
                    await ctx.db.kv_set(_KV_NOTIFIED_DATE, today)
                    await ctx.db.kv_set(_KV_NOTIFIED_PROBLEM, "")
        else:
            result = await request_anyrouter(settings.anyrouter_relay_socket, settings.anyrouter_relay_token, "status")
            today, _ = _due_for_today()
            if str(result.get("status") or "") in _SUCCESS_STATUSES and str(result.get("date") or "") == today:
                await ctx.db.kv_set(_KV_NOTIFIED_DATE, today)
                await ctx.db.kv_set(_KV_NOTIFIED_PROBLEM, "")
        reply = format_checkin_notice(result)
    try:
        await ctx.reply(msg, reply)
    except (PluginSendError, PermissionError):
        raise StopProcessing from None


@plugin.setup
async def setup(ctx: PluginContext) -> None:
    global _task
    if _task and not _task.done():
        _task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _task
        _task = None
    if not _is_configured():
        return
    _task = asyncio.create_task(_loop(ctx), name="anyrouter-checkin")
    log.info("AnyRouter 签到监控已启动（每日 %s 起每 %s 分钟）", settings.anyrouter_checkin_time, settings.anyrouter_poll_min)


@plugin.teardown
async def teardown(ctx: PluginContext) -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await _task
    _task = None
