"""抖音登录掉线巡检与受控单会话续火花 QQ 提醒插件。

- 登录巡检：仅只读查 status，断网绝不误报；仅确认掉线/账号不符才发 QQ 提醒。
- 续火花：仅当显式启用且到点后，经 Fedora 私有中继触发受控单次续火花（目标身份绑定、
  权威状态为 due、输入框无草稿、自然日发送前原子持久化防重、不跨日补发），结果发 QQ 提醒。
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
from datetime import datetime
from typing import Any

from botheart.config import settings
from botheart.douyin_recovery import request_recovery, request_streak
from botheart.douyin_streak import SHANGHAI_TZ
from botheart.guardrails import GuardrailBlocked
from botheart.logging import get_logger
from botheart.plugins.base import BotPlugin, PluginContext, PluginSendError, StopProcessing
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform

log = get_logger(__name__)

plugin = BotPlugin(
    name="douyin_watch",
    description="抖音登录掉线提醒与受控单会话续火花",
    version="1.1",
    author="BotHeart",
)

_NOTIFY_PLATFORMS = (Platform.QQ.value, Platform.QQBOT.value, Platform.WEIXIN.value)
_WATCH_DEVICE_SCOPE = hashlib.sha256(b"botheart:douyin-watch:status").hexdigest()
_ALERT_STATES = frozenset({"login_required", "account_mismatch"})
_STREAK_DONE_STATUSES = frozenset({"already_renewed", "renewed_confirmed", "sent_confirmed"})
_KV_ALERT_STATE = "douyin:watch:alert_state"
_KV_LAST_STATE = "douyin:watch:last_state"
_KV_LAST_CHECK = "douyin:watch:last_check"
_KV_STREAK_NOTIFIED_DATE = "douyin:streak:notified_date"
_KV_STREAK_NOTIFIED_PROBLEM = "douyin:streak:notified_problem"

_STATE_TEXT = {
    "ready": "已登录（原账号与消息页正常）",
    "login_required": "已掉线，需要重新登录",
    "account_mismatch": "当前登录账号与预期不符",
    "checking": "恢复服务正在处理中",
    "unavailable": "暂时无法确认（网络或本地浏览器不可达）",
    "unconfigured": "未配置",
}

_task: asyncio.Task | None = None
_streak_lock = asyncio.Lock()


def _owner_channel() -> ChatChannel | None:
    raw = (settings.douyin_recovery_owner_channel or "").strip()
    parts = raw.split(":", 2)
    if len(parts) == 3 and parts[0] in _NOTIFY_PLATFORMS and parts[1] == "private" and parts[2]:
        return ChatChannel(platform=Platform(parts[0]), channel_type=ChannelType.PRIVATE, channel_id=parts[2])
    return None


def _is_configured() -> bool:
    return bool(_owner_channel() and settings.douyin_recovery_socket and settings.douyin_recovery_token)


def _streak_due_today(now: float | None = None) -> tuple[str, bool]:
    ts = time.time() if now is None else now
    local = datetime.fromtimestamp(ts, SHANGHAI_TZ)
    today = local.date().isoformat()
    raw_clock = (settings.douyin_streak_time or "09:00").strip()
    try:
        target = datetime.strptime(raw_clock, "%H:%M").time()
    except ValueError:
        target = datetime.strptime("09:00", "%H:%M").time()
    return today, local.time() >= target


async def _authorized(ctx: PluginContext, msg: ChatMessage) -> bool:
    channel = msg.channel
    if (ctx is None or ctx.msg is not msg or msg.is_self or msg.trigger != "message"
            or msg.platform != channel.platform or channel.channel_type != ChannelType.PRIVATE
            or not settings.douyin_recovery_owner_channel
            or channel.key() != settings.douyin_recovery_owner_channel):
        return False
    expected_sender = "console_user" if (msg.platform == Platform.CONSOLE and channel.channel_id == "console") else channel.channel_id
    return bool(msg.sender_id and msg.sender_id == expected_sender and await ctx.is_owner(msg))


def _alert_message(state: str) -> str:
    if state == "login_required":
        return "⚠️ 抖音登录提醒：Fedora 上的抖音会话已掉线。请打开伴侣 App「恢复抖音登录」扫码恢复（不会自动补发消息）。"
    return "⚠️ 抖音登录提醒：Fedora 上的抖音当前登录账号与预期不符，请到 Fedora 核对（不会自动补发消息）。"


def format_streak_notice(result: dict[str, Any]) -> str:
    status = str(result.get("status") or "unavailable")
    target = str(result.get("target") or "目标会话")
    days = int(result.get("days") or 0)
    msg = str(result.get("message") or "").strip()
    day_note = f"（当前 {days} 天）" if days > 0 else ""
    if status == "renewed_confirmed":
        return f"🔥 抖音续火花成功（{target}）：{msg or '已发送并确认今日火花点亮'}"
    if status == "sent_confirmed":
        return f"🔥 抖音续火花已发送（{target}）：{msg or '已发送「1」，等待对方回复点亮'}"
    if status == "already_renewed":
        return f"✅ 抖音今日火花已续（{target}）：{msg or '今日已点亮' + day_note}"
    if status == "due":
        return f"⏳ 抖音今日火花待续（{target}）：{msg or '尚未续火花' + day_note}"
    if status == "draft_not_empty":
        return f"⚠️ 抖音续火花暂停（{target}）：{msg or '检测到输入框有未发送草稿，已停止发送'}"
    if status == "editor_obscured":
        return f"⚠️ 抖音续火花暂停（{target}）：{msg or '检测到输入框被弹窗遮挡，已停止发送'}"
    if status == "broken_to_recover":
        return f"⚠️ 抖音火花已中断（{target}）：{msg or '已进入待重燃，不跨日自动补发'}"
    if status == "uncertain":
        return f"⚠️ 抖音续火花结果不明（{target}）：{msg or '页面确认超时，同日不自动补发，请人工核对'}"
    if status == "disabled":
        return f"抖音自动续火花未启用（{target}）。"
    if status == "scheduled_future":
        return f"🗓️ 抖音续火花已就绪（{target}）：{msg or '按约定明日生效，今日不发送'}"
    return f"⚠️ 抖音续火花异常（{target}）：{msg or status}"


async def poll_once(ctx: PluginContext, *, now: float | None = None) -> str:
    """只读检查一次抖音登录状态；仅确认掉线/账号不符才提醒，断网不误报。"""
    if not _is_configured():
        return "unconfigured"
    channel = _owner_channel()
    assert channel is not None
    result = await request_recovery(
        settings.douyin_recovery_socket,
        settings.douyin_recovery_token,
        "status",
        _WATCH_DEVICE_SCOPE,
    )
    state = str(result.get("state") or "unavailable")
    await ctx.db.kv_set(_KV_LAST_STATE, state)
    await ctx.db.kv_set(_KV_LAST_CHECK, str(time.time()))

    if state in _ALERT_STATES:
        previous_alert = await ctx.db.kv_get(_KV_ALERT_STATE) or ""
        if previous_alert != state:
            try:
                await ctx.send_text(channel, _alert_message(state), record_history=False)
            except GuardrailBlocked:
                raise
            except Exception:
                log.exception("抖音掉线提醒发送失败: state=%s", state)
                return state
            await ctx.db.kv_set(_KV_ALERT_STATE, state)
        return state

    if state != "ready":
        return state

    previous_alert = await ctx.db.kv_get(_KV_ALERT_STATE) or ""
    if previous_alert in _ALERT_STATES:
        try:
            await ctx.send_text(
                channel,
                "✅ 抖音登录已恢复（原账号与消息页正常；不会自动补发消息）。",
                record_history=False,
            )
        except GuardrailBlocked:
            raise
        except Exception:
            log.exception("抖音恢复提醒发送失败")
            return state
        await ctx.db.kv_set(_KV_ALERT_STATE, "")
        # Recovery itself never triggers immediate catch-up send in the same tick.
        return state

    if settings.douyin_streak_enabled:
        await poll_streak_once(ctx, now=now)
    return state


async def poll_streak_once(ctx: PluginContext, *, now: float | None = None) -> dict[str, Any]:
    """到点后执行一次受控抖音续火花，并向主人 QQ 私聊汇报成功或问题。"""
    if not _is_configured() or not settings.douyin_streak_enabled:
        return {"status": "disabled"}
    channel = _owner_channel()
    assert channel is not None
    today, is_due = _streak_due_today(now)
    if not is_due:
        return {"status": "waiting", "date": today}
    if (await ctx.db.kv_get(_KV_STREAK_NOTIFIED_DATE)) == today:
        return {"status": "already_notified", "date": today}

    result = await request_streak(settings.douyin_recovery_socket, settings.douyin_recovery_token, "renew")
    status = str(result.get("status") or "unavailable")

    if status in _STREAK_DONE_STATUSES:
        try:
            await ctx.send_text(channel, format_streak_notice(result), record_history=False)
        except GuardrailBlocked:
            raise
        except Exception:
            log.exception("抖音续火花结果提醒发送失败")
            return result
        await ctx.db.kv_set(_KV_STREAK_NOTIFIED_DATE, today)
        await ctx.db.kv_set(_KV_STREAK_NOTIFIED_PROBLEM, "")
        return result

    # Unavailable / login_required / future schedule stay silent on background polls.
    if status in ("unavailable", "login_required", "account_mismatch", "disabled", "unconfigured", "scheduled_future"):
        return result

    problem_key = f"{today}:{status}"
    if (await ctx.db.kv_get(_KV_STREAK_NOTIFIED_PROBLEM)) != problem_key:
        try:
            await ctx.send_text(channel, format_streak_notice(result), record_history=False)
        except GuardrailBlocked:
            raise
        except Exception:
            log.exception("抖音续火花异常提醒发送失败: status=%s", status)
            return result
        await ctx.db.kv_set(_KV_STREAK_NOTIFIED_PROBLEM, problem_key)
    return result


async def _loop(ctx: PluginContext) -> None:
    while True:
        try:
            await poll_once(ctx)
        except asyncio.CancelledError:
            raise
        except GuardrailBlocked as exc:
            log.info("抖音巡检已暂停：%s", exc)
        except Exception:
            log.exception("抖音巡检异常")
        await asyncio.sleep(max(60, int(settings.douyin_recovery_poll_min) * 60))


@plugin.command("douyin", aliases=("抖音",), description="查看抖音登录/火花状态，/douyin renew 受控续火花", permission="owner")
async def cmd_douyin(ctx: PluginContext, msg: ChatMessage, args: str) -> None:
    if not await _authorized(ctx, msg):
        return
    if not _is_configured():
        reply = "抖音恢复与火花服务未配置。"
    else:
        arg = (args or "").strip().lower()
        if arg in ("renew", "续火花", "发火花"):
            async with _streak_lock:
                res = await request_streak(settings.douyin_recovery_socket, settings.douyin_recovery_token, "manual_renew")
            today, _ = _streak_due_today()
            if str(res.get("status") or "") in _STREAK_DONE_STATUSES and str(res.get("date") or "") == today:
                await ctx.db.kv_set(_KV_STREAK_NOTIFIED_DATE, today)
                await ctx.db.kv_set(_KV_STREAK_NOTIFIED_PROBLEM, "")
            reply = format_streak_notice(res)
        else:
            state = await poll_once(ctx)
            lines = [f"抖音登录状态：{_STATE_TEXT.get(state, state)}"]
            if state == "ready":
                st = await request_streak(settings.douyin_recovery_socket, settings.douyin_recovery_token, "status")
                if st.get("status") != "unconfigured":
                    lines.append(format_streak_notice(st))
            reply = "\n".join(lines)
    try:
        await ctx.reply(msg, reply, record_history=False)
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
    _task = asyncio.create_task(_loop(ctx), name="douyin-watch")
    log.info("抖音巡检已启动（每 %s 分钟，自动续火花=%s）", settings.douyin_recovery_poll_min, settings.douyin_streak_enabled)


@plugin.teardown
async def teardown(ctx: PluginContext) -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await _task
    _task = None
