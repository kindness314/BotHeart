"""抖音登录掉线巡检与受控单会话续火花 QQ 提醒插件。

- 登录巡检：仅只读查 status，断网绝不误报；仅确认掉线/账号不符才发 QQ 提醒。
- 续火花：仅当显式启用且到点后，经 Fedora 私有中继触发受控单次续火花（目标身份绑定、
  权威状态为 due、输入框无草稿、自然日发送前原子持久化防重、不跨日补发），结果发 QQ 提醒。
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import re
import time
from datetime import datetime
from typing import Any

from botheart.config import settings
from botheart.core.outbound_history import record_safe_plugin_event
from botheart.douyin_recovery import request_recovery, request_streak
from botheart.douyin_streak import SHANGHAI_TZ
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
    name="douyin_watch",
    description="抖音登录掉线提醒、受控续火花与全链路兜底保障",
    version="1.2",
    author="BotHeart",
)

_NOTIFY_PLATFORMS = (Platform.QQ.value, Platform.QQBOT.value, Platform.WEIXIN.value)
_WATCH_DEVICE_SCOPE = hashlib.sha256(b"botheart:douyin-watch:status").hexdigest()
_ALERT_STATES = frozenset({"login_required", "account_mismatch"})
_STREAK_DONE_STATUSES = frozenset({"already_renewed", "renewed_confirmed", "sent_confirmed"})
_KV_ALERT_STATE = "douyin:watch:alert_state"
_KV_RECOVERY_NOTIFY_PENDING = "douyin:watch:recovery_notify_pending"
_KV_LAST_STATE = "douyin:watch:last_state"
_KV_LAST_CHECK = "douyin:watch:last_check"
_KV_UNAVAILABLE_SINCE = "douyin:watch:unavailable_since"
_KV_UNAVAILABLE_COUNT = "douyin:watch:unavailable_count"
_KV_UNAVAILABLE_ALERT_DATE = "douyin:watch:unavailable_alert_date"
_KV_LAST_HEAL_TS = "douyin:watch:last_heal_ts"
_KV_STREAK_NOTIFIED_DATE = "douyin:streak:notified_date"
_KV_STREAK_NOTIFIED_PROBLEM = "douyin:streak:notified_problem"
_KV_STREAK_SETTLED_DATE = "douyin:streak:settled_date"
_KV_COMPANION_MIRROR_KEY = "douyin:watch:companion_mirror_key"
_KV_EVENING_CHECK_DATE = "douyin:streak:evening_check_date"
_KV_GRAY_REMINDER_DATE = "douyin:streak:gray_reminder_date"
_STREAK_SETTLED_NON_RETRYABLE = frozenset({
    "uncertain",
    "broken_to_recover",
    "draft_not_empty",
    "editor_obscured",
    "scheduled_future",
})

_UNAVAILABLE_ALERT_SECONDS = 30 * 60
_HEAL_COOLDOWN_SECONDS = 30 * 60
_EVENING_REDLINE_HHMM = (21, 0)
_EVENING_GRAY_HHMM = (21, 30)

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
    return await is_owner_private_or_paired(ctx, msg, settings.douyin_recovery_owner_channel)


def _alert_message(state: str) -> str:
    if state == "login_required":
        return "⚠️ 抖音登录提醒：Fedora 上的抖音会话已掉线。请打开伴侣 App「恢复抖音登录」扫码恢复（不会自动补发消息）。"
    return "⚠️ 抖音登录提醒：Fedora 上的抖音当前登录账号与预期不符，请到 Fedora 核对（不会自动补发消息）。"


def format_streak_notice(result: dict[str, Any]) -> str:
    status = str(result.get("status") or "unavailable")
    target = str(result.get("target") or "目标会话")
    try:
        days = int(result.get("days") or 0)
    except (TypeError, ValueError):
        days = 0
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
        broken_list = result.get("broken_targets") or []
        first_clean = re.sub(r"\s*[（(]\s*\d+\s*天\s*[）)]\s*$", "", str(broken_list[0])).strip() if broken_list else ""
        hint = (
            f"（回复 /douyin 确认续火花 {first_clean} 或 /douyin 确认续火花 全部 后将继续自动续火）"
            if first_clean
            else "（回复 /douyin 确认续火花 后将继续自动续火）"
        )
        return f"⚠️ 抖音火花已中断（{target}）：{msg or '已进入待重燃' + hint}"
    if status == "uncertain":
        return f"⚠️ 抖音续火花结果不明（{target}）：{msg or '页面确认超时，同日不自动补发，请人工核对'}"
    if status == "disabled":
        return f"抖音自动续火花未启用（{target}）。"
    if status == "scheduled_future":
        return f"🗓️ 抖音续火花已就绪（{target}）：{msg or '按约定明日生效，今日不发送'}"
    return f"⚠️ 抖音续火花异常（{target}）：{msg or status}"


async def _bg_channel_allowed(ctx: PluginContext, channel: ChatChannel) -> bool:
    """后台投递前严格（fail-closed）复核最新拥有者绑定与会话总开关（R2-06）。"""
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


async def _notify_owner(
    ctx: PluginContext,
    channel: ChatChannel,
    text: str,
    *,
    reason: str = "抖音通知",
) -> bool:
    """向主人 QQ 发送通知；权限失效直接拒绝，QQ 送达失败时降级同步到伴侣 App 跨端提醒条。"""
    if not await _bg_channel_allowed(ctx, channel):
        log.warning("%s已跳过：目标会话 %s 已停用或不再具备拥有者授权", reason, channel.key())
        return False
    try:
        await ctx.send_text(channel, text)
        return True
    except GuardrailBlocked:
        raise
    except PermissionError:
        log.warning("%s被会话插件策略拒绝：%s", reason, channel.key())
        return False
    except Exception:
        log.exception("%s发送失败，已降级同步到伴侣 App 提醒条", reason)
        with contextlib.suppress(Exception):
            mirror_sig = hashlib.sha256(f"{reason}|{text}".encode("utf-8")).hexdigest()[:24]
            if (await ctx.db.kv_get(_KV_COMPANION_MIRROR_KEY)) != mirror_sig:
                await record_safe_plugin_event(ctx.db, channel, "douyin_watch", f"[QQ未送达] {text}")
                await ctx.db.kv_set(_KV_COMPANION_MIRROR_KEY, mirror_sig)
        return False


async def _handle_unavailable_safeguards(
    ctx: PluginContext,
    channel: ChatChannel,
    ts: float,
) -> str:
    """续火花启用时，对持续 unavailable 执行有限次浏览器自愈与 30 分钟失联升级告警。"""
    today, is_due = _streak_due_today(ts)
    prev_since_raw = await ctx.db.kv_get(_KV_UNAVAILABLE_SINCE) or ""
    try:
        since_ts = float(prev_since_raw) if prev_since_raw else ts
    except ValueError:
        since_ts = ts
    if not prev_since_raw:
        await ctx.db.kv_set(_KV_UNAVAILABLE_SINCE, str(since_ts))
    try:
        count = int(await ctx.db.kv_get(_KV_UNAVAILABLE_COUNT) or "0") + 1
    except ValueError:
        count = 1
    await ctx.db.kv_set(_KV_UNAVAILABLE_COUNT, str(count))

    # 连续 >=2 次不可达且距上次自愈超过 30 分钟：尝试一次无害浏览器标签自愈并复查
    last_heal_raw = await ctx.db.kv_get(_KV_LAST_HEAL_TS) or ""
    try:
        last_heal_ts = float(last_heal_raw) if last_heal_raw else 0.0
    except ValueError:
        last_heal_ts = 0.0
    if count >= 2 and (ts - last_heal_ts) >= _HEAL_COOLDOWN_SECONDS:
        await ctx.db.kv_set(_KV_LAST_HEAL_TS, str(ts))
        heal_res = await request_streak(settings.douyin_recovery_socket, settings.douyin_recovery_token, "heal_reload")
        log.warning("抖音链路不可达，已尝试自动浏览器自愈: %s", heal_res.get("message") or heal_res.get("status"))
        recheck = await request_recovery(
            settings.douyin_recovery_socket,
            settings.douyin_recovery_token,
            "status",
            _WATCH_DEVICE_SCOPE,
        )
        new_state = str(recheck.get("state") or "unavailable")
        if new_state == "ready":
            await ctx.db.kv_set(_KV_LAST_STATE, "ready")
            await ctx.db.kv_set(_KV_UNAVAILABLE_SINCE, "")
            await ctx.db.kv_set(_KV_UNAVAILABLE_COUNT, "0")
            return "ready"

    # 过了每日续火花时间点且持续失联 >=30 分钟：升级告警（每日一次，双通道兜底）
    if is_due and (ts - since_ts) >= _UNAVAILABLE_ALERT_SECONDS:
        if (await ctx.db.kv_get(_KV_UNAVAILABLE_ALERT_DATE)) != today:
            mins = max(30, int((ts - since_ts) // 60))
            delivered = await _notify_owner(
                ctx,
                channel,
                f"⚠️ 抖音续火花链路持续失联已达 {mins} 分钟（Fedora / 隧道 / Chrome 不可达），自动自愈未恢复，请排查或手动续火花。",
                reason="抖音持续失联告警",
            )
            if delivered:
                await ctx.db.kv_set(_KV_UNAVAILABLE_ALERT_DATE, today)
    return "unavailable"


async def poll_evening_safety_checks(
    ctx: PluginContext,
    *,
    state: str,
    now: float | None = None,
) -> None:
    """晚间红线终检（21:00 未发/异常紧急告警）与 21:30 灰火花提醒（纯只读，绝不自动补发）。"""
    if not _is_configured() or not settings.douyin_streak_enabled:
        return
    channel = _owner_channel()
    if channel is None:
        return
    ts = time.time() if now is None else now
    local = datetime.fromtimestamp(ts, SHANGHAI_TZ)
    today = local.date().isoformat()
    hm = (local.hour, local.minute)

    if hm < _EVENING_REDLINE_HHMM:
        return

    need_evening = (await ctx.db.kv_get(_KV_EVENING_CHECK_DATE)) != today
    need_gray = hm >= _EVENING_GRAY_HHMM and (await ctx.db.kv_get(_KV_GRAY_REMINDER_DATE)) != today
    if not need_evening and not need_gray:
        return

    streak_status: dict[str, Any] | None = None
    if state == "ready":
        streak_status = await request_streak(settings.douyin_recovery_socket, settings.douyin_recovery_token, "status")

    # 1. 21:00 晚间红线终检：只要链路异常、掉线、还有待续(due)或结果不明/草稿阻断，立刻发紧急告警
    if need_evening:
        urgent_text = ""
        if state != "ready":
            urgent_text = (
                f"🚨 21:00 抖音火花晚间终检告警：当前登录/链路状态异常（{_STATE_TEXT.get(state, state)}），"
                "距 0 点不足 3 小时，请尽快人工核对续火花！"
            )
        elif streak_status is not None:
            st = str(streak_status.get("status") or "unavailable")
            due_list = streak_status.get("due_targets") or []
            # 已续/已发/已确认点亮/未启用/次日生效/仅有已断待确认且无待续目标时不炸紧急告警（R4-02）
            safe_statuses = ("already_renewed", "renewed_confirmed", "sent_confirmed", "disabled", "scheduled_future", "unconfigured")
            if st not in safe_statuses and not (st == "broken_to_recover" and not due_list):
                extra = f"（待续：{'、'.join(due_list[:6])}）" if due_list else ""
                urgent_text = (
                    f"🚨 21:00 抖音火花晚间终检告警：仍有未完成会话（{st}）{extra}。"
                    f"{streak_status.get('message') or ''} 请在 0 点前核对！"
                )
        if urgent_text:
            delivered = await _notify_owner(ctx, channel, urgent_text, reason="抖音晚间红线终检告警")
            if delivered:
                await ctx.db.kv_set(_KV_EVENING_CHECK_DATE, today)
        else:
            await ctx.db.kv_set(_KV_EVENING_CHECK_DATE, today)

    # 2. 21:30 灰火花温和提醒：今天已发「1」但对方至今未回复（火花仍灰）
    if need_gray and state == "ready":
        if streak_status is None:
            streak_status = await request_streak(settings.douyin_recovery_socket, settings.douyin_recovery_token, "status")
        st_gray = str(streak_status.get("status") or "unavailable")
        if st_gray in ("unavailable", "login_required", "account_mismatch"):
            # 瞬态不可达绝不写死当日灰火花提醒日期，留待下轮重试（R4-02）
            return
        unreplied = streak_status.get("unreplied_targets") or []
        if unreplied:
            msg_text = (
                f"🕯️ 21:30 抖音灰火花提醒：以下 {len(unreplied)} 个会话今日已发「1」但对方尚未回复"
                f"（距 0 点不足 2.5 小时），可按需手动戳一下：{'、'.join(unreplied[:8])}"
            )
            delivered = await _notify_owner(ctx, channel, msg_text, reason="抖音灰火花晚间提醒")
            if delivered:
                await ctx.db.kv_set(_KV_GRAY_REMINDER_DATE, today)
        else:
            await ctx.db.kv_set(_KV_GRAY_REMINDER_DATE, today)


async def poll_once(ctx: PluginContext, *, now: float | None = None) -> str:
    """只读检查一次抖音登录状态；仅确认掉线/账号不符才提醒，续火花开启时附带失联自愈与晚间兜底。"""
    if not _is_configured():
        return "unconfigured"
    channel = _owner_channel()
    if channel is None:
        return "unconfigured"
    ts = time.time() if now is None else now
    result = await request_recovery(
        settings.douyin_recovery_socket,
        settings.douyin_recovery_token,
        "status",
        _WATCH_DEVICE_SCOPE,
    )
    state = str(result.get("state") or "unavailable")
    await ctx.db.kv_set(_KV_LAST_STATE, state)
    await ctx.db.kv_set(_KV_LAST_CHECK, str(ts))

    if state in _ALERT_STATES:
        await ctx.db.kv_set(_KV_UNAVAILABLE_SINCE, "")
        await ctx.db.kv_set(_KV_UNAVAILABLE_COUNT, "0")
        previous_alert = await ctx.db.kv_get(_KV_ALERT_STATE) or ""
        if previous_alert != state:
            if await _notify_owner(ctx, channel, _alert_message(state), reason=f"抖音掉线提醒({state})"):
                await ctx.db.kv_set(_KV_ALERT_STATE, state)
        if settings.douyin_streak_enabled:
            await poll_evening_safety_checks(ctx, state=state, now=ts)
        return state

    if state != "ready":
        if settings.douyin_streak_enabled and state == "unavailable":
            state = await _handle_unavailable_safeguards(ctx, channel, ts)
        if state != "ready":
            if settings.douyin_streak_enabled:
                await poll_evening_safety_checks(ctx, state=state, now=ts)
            return state

    await ctx.db.kv_set(_KV_UNAVAILABLE_SINCE, "")
    await ctx.db.kv_set(_KV_UNAVAILABLE_COUNT, "0")

    previous_alert = await ctx.db.kv_get(_KV_ALERT_STATE) or ""
    if previous_alert in _ALERT_STATES:
        # 先分离登录态恢复与通知投递状态（R2-07）：本轮仍遵守不立即补发，但通知失败不再永久阻塞后续续火花
        await ctx.db.kv_set(_KV_ALERT_STATE, "")
        sent_ok = await _notify_owner(
            ctx,
            channel,
            "✅ 抖音登录已恢复（原账号与消息页正常；不会自动补发消息）。",
            reason="抖音恢复提醒",
        )
        await ctx.db.kv_set(_KV_RECOVERY_NOTIFY_PENDING, "" if sent_ok else "1")
        # Recovery itself never triggers immediate catch-up send in the same tick.
        return state

    if (await ctx.db.kv_get(_KV_RECOVERY_NOTIFY_PENDING)) == "1":
        if await _notify_owner(
            ctx,
            channel,
            "✅ 抖音登录已恢复（原账号与消息页正常；不会自动补发消息）。",
            reason="抖音恢复提醒补发",
        ):
            await ctx.db.kv_set(_KV_RECOVERY_NOTIFY_PENDING, "")

    if settings.douyin_streak_enabled:
        await poll_streak_once(ctx, now=ts)
        await poll_evening_safety_checks(ctx, state="ready", now=ts)
    return state


async def poll_streak_once(ctx: PluginContext, *, now: float | None = None) -> dict[str, Any]:
    """到点后执行一次受控抖音续火花，并向主人 QQ 私聊汇报成功或问题。"""
    if not _is_configured() or not settings.douyin_streak_enabled:
        return {"status": "disabled"}
    channel = _owner_channel()
    if channel is None:
        return {"status": "disabled"}
    today, is_due = _streak_due_today(now)
    if not is_due:
        return {"status": "waiting", "date": today}

    async with _streak_lock:
        if (await ctx.db.kv_get(_KV_STREAK_NOTIFIED_DATE)) == today:
            return {"status": "already_notified", "date": today}
        if (await ctx.db.kv_get(_KV_STREAK_SETTLED_DATE)) == today:
            # 当日已进入待人工确认/不可自动重发终态，不再每 10 分钟重复向 Fedora 发 op=renew（R4-01）
            return {"status": "already_settled", "date": today}
        result = await request_streak(settings.douyin_recovery_socket, settings.douyin_recovery_token, "renew")
        status = str(result.get("status") or "unavailable")

        if status in _STREAK_DONE_STATUSES:
            if await _notify_owner(ctx, channel, format_streak_notice(result), reason="抖音续火花结果提醒"):
                await ctx.db.kv_set(_KV_STREAK_NOTIFIED_DATE, today)
                await ctx.db.kv_set(_KV_STREAK_NOTIFIED_PROBLEM, "")
                await ctx.db.kv_set(_KV_STREAK_SETTLED_DATE, today)
            return result

        if status == "scheduled_future":
            await ctx.db.kv_set(_KV_STREAK_SETTLED_DATE, today)
            return result

        # Unavailable / login_required / account_mismatch / disabled stay silent on background polls and may retry later.
        if status in ("unavailable", "login_required", "account_mismatch", "disabled", "unconfigured"):
            return result

        broken_sig = ",".join(sorted(str(x) for x in (result.get("broken_targets") or [])))
        problem_key = f"{today}:{status}:{broken_sig}"
        if (await ctx.db.kv_get(_KV_STREAK_NOTIFIED_PROBLEM)) != problem_key:
            if await _notify_owner(ctx, channel, format_streak_notice(result), reason=f"抖音续火花异常提醒({status})"):
                await ctx.db.kv_set(_KV_STREAK_NOTIFIED_PROBLEM, problem_key)
        if status in _STREAK_SETTLED_NON_RETRYABLE:
            await ctx.db.kv_set(_KV_STREAK_SETTLED_DATE, today)
        return result


async def _format_health_report(ctx: PluginContext) -> str:
    """全链路只读体检（隧道、登录、Chrome 标签、8 个会话状态、今日防重与通知通道）。"""
    rec = await request_recovery(
        settings.douyin_recovery_socket,
        settings.douyin_recovery_token,
        "status",
        _WATCH_DEVICE_SCOPE,
    )
    rec_state = str(rec.get("state") or "unavailable")
    st = await request_streak(settings.douyin_recovery_socket, settings.douyin_recovery_token, "health")
    notified_date = await ctx.db.kv_get(_KV_STREAK_NOTIFIED_DATE) or "无"
    unavail_cnt = await ctx.db.kv_get(_KV_UNAVAILABLE_COUNT) or "0"
    evening_date = await ctx.db.kv_get(_KV_EVENING_CHECK_DATE) or "无"

    channel = _owner_channel()
    qq_online = "未知"
    if ctx.adapters is not None and channel is not None:
        adp = ctx.adapters.get(channel.platform)
        gw = getattr(adp, "gateway", None)
        if gw is not None:
            qq_online = "在线" if getattr(gw, "connected", False) else "离线"
        elif adp is not None:
            qq_online = "已注册"

    lines = [
        "🩺 抖音续火花全链路体检",
        f"- 隧道与登录：{_STATE_TEXT.get(rec_state, rec_state)}（连续不可达次数={unavail_cnt}）",
    ]
    if "chat_tabs" in st:
        lines.append(f"- Chrome /chat 标签页：{st['chat_tabs']} 个（正常应为 1）")
    lines.append(f"- 火花总览：{format_streak_notice(st)}")
    due_targets = st.get("due_targets") or []
    unreplied = st.get("unreplied_targets") or []
    broken_targets = st.get("broken_targets") or []
    confirmed_recover = st.get("confirmed_recover_targets") or []
    if due_targets:
        lines.append(f"- 待续会话：{'、'.join(due_targets)}")
    if broken_targets:
        lines.append(f"- 已断待确认：{'、'.join(broken_targets)}（回复 /douyin 确认续火花 可继续续）")
    if confirmed_recover:
        lines.append(f"- 已确认断火重续：{'、'.join(confirmed_recover)}")
    if unreplied:
        lines.append(f"- 已发待对方回复：{'、'.join(unreplied)}")
    lines.append(f"- 通知通道：{channel.platform.value if channel else '未配'}={qq_online}（失败自动同步伴侣 App 提醒条）")
    lines.append(f"- 今日账本：已汇报日期={notified_date}｜21:00 终检日期={evening_date}")
    return "\n".join(lines)


async def _loop(ctx: PluginContext) -> None:
    await asyncio.sleep(3)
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


@plugin.command(
    "douyin",
    aliases=("抖音",),
    description="查看抖音状态：/douyin check 全链路体检，/douyin renew 受控续火花，/douyin 确认续火花 [昵称|全部] 确认断火继续续，/douyin heal 浏览器自愈",
    permission="owner",
)
async def cmd_douyin(ctx: PluginContext, msg: ChatMessage, args: str) -> None:
    if not await _authorized(ctx, msg):
        return
    if not _is_configured():
        reply = "抖音恢复与火花服务未配置。"
    else:
        raw_arg = (args or "").strip()
        parts = raw_arg.split(None, 1)
        sub = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub in ("renew", "续火花", "发火花"):
            async with _streak_lock:
                res = await request_streak(settings.douyin_recovery_socket, settings.douyin_recovery_token, "manual_renew")
            today, _ = _streak_due_today()
            if str(res.get("status") or "") in _STREAK_DONE_STATUSES and str(res.get("date") or "") == today:
                await ctx.db.kv_set(_KV_STREAK_NOTIFIED_DATE, today)
                await ctx.db.kv_set(_KV_STREAK_NOTIFIED_PROBLEM, "")
            reply = format_streak_notice(res)
        elif sub in ("confirm", "确认续火花", "继续续", "重燃", "确认"):
            async with _streak_lock:
                res = await request_streak(
                    settings.douyin_recovery_socket,
                    settings.douyin_recovery_token,
                    "confirm_recover",
                    target=rest,
                )
            today, _ = _streak_due_today()
            if str(res.get("status") or "") in _STREAK_DONE_STATUSES and str(res.get("date") or "") == today:
                await ctx.db.kv_set(_KV_STREAK_NOTIFIED_DATE, today)
                await ctx.db.kv_set(_KV_STREAK_NOTIFIED_PROBLEM, "")
            confirmed = res.get("confirmed_recover_targets") or []
            prefix = f"✅ 已确认断火继续续（{'、'.join(confirmed)}），后续也会持续按日续火。\n" if confirmed else ""
            reply = prefix + format_streak_notice(res)
        elif sub in ("check", "health", "自检", "体检"):
            reply = await _format_health_report(ctx)
        elif sub in ("heal", "自愈", "刷新"):
            async with _streak_lock:
                res = await request_streak(settings.douyin_recovery_socket, settings.douyin_recovery_token, "heal_reload")
            reply = f"🔧 {res.get('message') or res.get('status')}"
        else:
            state = await poll_once(ctx)
            lines = [f"抖音登录状态：{_STATE_TEXT.get(state, state)}"]
            if state == "ready":
                st = await request_streak(settings.douyin_recovery_socket, settings.douyin_recovery_token, "status")
                if st.get("status") != "unconfigured":
                    lines.append(format_streak_notice(st))
            reply = "\n".join(lines)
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
