"""把模型解析出的时间和意图转换为当前会话的提醒规则。"""
from __future__ import annotations

import time
from datetime import date, datetime, time as day_time, timedelta

from botheart.core.clock import from_ts, to_ts
from botheart.core.scheduler import reminder_source_label
from botheart.logging import get_logger
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChannelType, Platform

log = get_logger(__name__)

plugin = BotPlugin(
    name="reminder",
    description="定时提醒",
    version="1.0",
    author="BotHeart",
)

_TIME_DESC = "只选 delay_minutes、run_at、daily_time 之一。每周用 daily_time 加 weekdays，每天省略 weekdays。"
_CLOCK = {"type": "string", "description": "循环提醒的当地 HH:MM"}
_DAYS = {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 7},
         "minItems": 1, "maxItems": 7, "description": "周一=1，周日=7；例如周一周三传 [1,3]"}
_UNTIL = {"type": "string", "description": "含当天的截止日 YYYY-MM-DD，空串表示无截止日"}
_AT = {"type": "string", "description": "一次性提醒的当地日期时间 YYYY-MM-DD HH:MM"}
_ID = {"type": "string", "description": "list_reminders 返回的提醒 ID"}
_APP_DESTINATION = '配对的 QQ 私聊'
_LEGACY_DESTINATION = '旧版 App 提醒无投递通道，请取消后重新登记。'


def _format_time(timestamp: float) -> str:
    return from_ts(timestamp).strftime("%Y-%m-%d %H:%M")


def _parse_run_at(raw: str) -> float:
    text = raw.strip()
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        dt = datetime.strptime(text, "%Y-%m-%d %H:%M")
    return to_ts(dt)


def _format_rule(row: dict) -> str:
    days = row['weekdays']
    rule = "" if row['kind'] in {'once', 'source'} else (
        "每周" + "、".join("一二三四五六日"[int(day) - 1] for day in days)
        if days and days != '1234567' else "每天"
    ) + f" {row['time_of_day']}，"
    end = f"，截止 {row['until_date']}（含当天）" if row['until_date'] else ""
    return f"{rule}下一次 {_format_time(row['next_at'])}{end}"


async def _require_ctx(ctx: PluginContext):
    """工具依赖：调度器与当前会话（确定回投通道；伴侣端必须校验拥有者身份）。"""
    if ctx.scheduler is None:
        return None, None, "提醒功能还没准备好"
    if ctx.msg is None or getattr(ctx.msg, "is_self", False):
        return None, None, "无法确定当前会话"
    if ctx.msg.channel.platform == Platform.COMPANION:
        is_owner_fn = getattr(ctx, "is_owner", None)
        if ctx.msg.channel.channel_type != ChannelType.PRIVATE or (is_owner_fn is not None and not await is_owner_fn(ctx.msg)):
            return None, None, "伴侣端仅拥有者私聊可管理提醒"
        paired = ctx.msg.paired_qq
        if paired is None:
            return None, None, '无法确定配对的 QQ 私聊，请在 App 中检查配对。'
        return ctx.scheduler, paired.key(), None
    return ctx.scheduler, ctx.msg.channel.key(), None


def _legacy_key(ctx: PluginContext) -> str:
    return ctx.msg.channel.key() if ctx.msg.channel.platform == Platform.COMPANION else ''


async def _actor(ctx: PluginContext) -> tuple[str, bool] | None:
    if ctx.person_id_of is None:
        return None
    return await ctx.person_id_of(ctx.msg), await ctx.is_owner(ctx.msg)


@plugin.tool(
    "schedule_reminder",
    description=("新建 BotHeart 定时提醒，届时发到当前会话。App 聊天登记时请说明提醒会发到配对的 QQ 私聊。"
                 f"明确的时间和内容可直接登记。{_TIME_DESC}"),
    parameters={
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "提醒内容，如「喝水」「开会」"},
            "delay_minutes": {"type": "integer", "description": "N 分钟后提醒（相对时间），0 表示不用此方式"},
            "run_at": _AT,
            "daily_time": _CLOCK,
            "weekdays": _DAYS,
            "until_date": _UNTIL,
        },
        "required": ["content"],
    },
)
async def _schedule(
    ctx: PluginContext,
    content: str = "",
    delay_minutes: int = 0,
    run_at: str = "",
    daily_time: str = "",
    weekdays: list[int] | None = None,
    until_date: str = "",
) -> str:
    """登记一条提醒；返回给 LLM 的事实文本（由 LLM 组织成人话回复）。"""
    scheduler, channel_key, err = await _require_ctx(ctx)
    if err:
        return err
    content = (content or "").strip()[:200]
    if not content:
        return "缺少提醒内容"

    run_at_s = (run_at or "").strip() if isinstance(run_at, str) else ""
    daily_time_s = (daily_time or "").strip() if isinstance(daily_time, str) else ""
    until_date_s = (until_date or "").strip() if isinstance(until_date, str) else ""
    created_by = ctx.msg.sender_name or ctx.msg.sender_id
    modes = sum(bool(x) for x in (delay_minutes, run_at_s, daily_time_s))
    if modes != 1:
        return f"时间方式必须且只能填一种（{_TIME_DESC}）"
    if (weekdays is not None or until_date_s) and not daily_time_s:
        return "weekdays 和 until_date 只用于循环提醒"

    try:
        if delay_minutes:
            if type(delay_minutes) is not int or not 1 <= delay_minutes <= 60 * 24 * 30:
                return "delay_minutes 超出范围（1 分钟 ~ 30 天）"
            timestamp = time.time() + delay_minutes * 60
        elif run_at_s:
            timestamp = _parse_run_at(run_at_s)
            if timestamp <= time.time():
                return "run_at 是过去的时间，无法登记"
        actor = await _actor(ctx)
        creator_id, is_owner = actor if actor is not None else ('', False)
        async with scheduler.db.transaction():
            active = await scheduler.list_active(channel_key)
            for row in active:
                if not row['origin'] and row['content'].strip() == content:
                    destination = f'，到时发到{_APP_DESTINATION}' if _legacy_key(ctx) else ''
                    return f"已有相同提醒（id={row['id']}）{destination}，如需改时间可原地修改"
            if sum(not row['origin'] for row in active) >= 20:
                return "本会话手动提醒太多了（上限 20 条），先清理一些再登记"
            if (creator_id and not is_owner and ctx.msg.channel.channel_type == ChannelType.GROUP
                    and sum(not row['origin'] and row['created_by_id'] == creator_id for row in active) >= 5):
                return "你在本群的手动提醒已达上限（5 条），请先清理再登记"
            if daily_time_s:
                rid = await scheduler.add_recurring(channel_key, daily_time_s, weekdays if weekdays is not None else list(range(1, 8)),
                                                    until_date_s, content, created_by, created_by_id=creator_id)
            else:
                rid = await scheduler.add_once(channel_key, timestamp, content, created_by, created_by_id=creator_id)
            row = next(row for row in await scheduler.list_active(channel_key) if row['id'] == rid)
            destination = f'，到时发到{_APP_DESTINATION}' if _legacy_key(ctx) else ''
            return f"已登记提醒（id={rid}）：{_format_rule(row)}，提醒「{content}」{destination}"
    except ValueError as exc:
        return f"登记失败：{exc}"


@plugin.tool(
    "list_reminders",
    description=("列出当前会话（App 聊天使用配对的 QQ 私聊）的有效提醒、来源和下一次触发时间。"
                 "仅手动提醒可在这里修改、跳过或取消。已触发或投递结果请用 reminder_history。"),
    parameters={"type": "object", "properties": {}},
)
async def _list(ctx: PluginContext) -> str:
    scheduler, channel_key, err = await _require_ctx(ctx)
    if err:
        return err
    rows = await scheduler.list_active(channel_key)
    visible = {''}
    for origin, permission in tuple(scheduler.source_permissions.items()):
        if await permission(channel_key):
            visible.add(origin)
    rows = [row for row in rows if row['origin'] in visible]
    legacy_key = _legacy_key(ctx)
    legacy_rows = [row for row in await scheduler.list_active(legacy_key) if not row['origin']] if legacy_key else []
    heading = f'{_APP_DESTINATION}进行中的提醒' if legacy_key else '进行中的提醒'
    lines = [f"- {row['id']}｜{reminder_source_label(row['origin'])}｜{_format_rule(row)}｜{row['content']}" for row in rows]
    if legacy_rows:
        lines.append(_LEGACY_DESTINATION)
        lines.extend(f"- {row['id']}｜{_format_rule(row)}｜{row['content']}" for row in legacy_rows)
    if lines:
        return f"{heading}：\n" + "\n".join(lines)
    return f'{_APP_DESTINATION}当前没有进行中的提醒' if legacy_key else '当前没有进行中的提醒'


@plugin.tool(
    "cancel_reminder",
    description="取消一个手动提醒。先用 list_reminders 查找 ID，来源提醒由各自的来源管理。",
    parameters={
        "type": "object",
        "properties": {
            "reminder_id": _ID,
        },
        "required": ["reminder_id"],
    },
)
async def _cancel(ctx: PluginContext, reminder_id: str = "") -> str:
    scheduler, channel_key, err = await _require_ctx(ctx)
    if err:
        return err
    rid = (reminder_id or "").strip()
    if not rid:
        return "缺少 reminder_id"
    try:
        actor = await _actor(ctx)
        ok = await scheduler.cancel(rid, channel_key, actor=actor)
        if not ok and (legacy_key := _legacy_key(ctx)):
            ok = await scheduler.cancel(rid, legacy_key, actor=actor)
    except ValueError as exc:
        return f"操作失败：{exc}"
    return f"已取消提醒 {rid}" if ok else f"未取消提醒 {rid}（可能正在发送、已结束或不属于本会话）"


@plugin.tool(
    "manage_reminder",
    description=("原地修改手动提醒或跳过下一次手动循环提醒。已有 ID 直接用，否则先按内容用 list_reminders 查找。"
                 "update 只传要改的字段；skip_next 只传 ID 和 action。跳过一次后按原规则继续。"),
    parameters={"type": "object", "properties": {
        "reminder_id": _ID,
        "action": {"type": "string", "enum": ["update", "skip_next"]},
        "content": {"type": "string", "description": "新的提醒内容"},
        "run_at": _AT, "daily_time": _CLOCK, "weekdays": _DAYS, "until_date": _UNTIL,
    }, "required": ["reminder_id", "action"], "additionalProperties": False},
)
async def _manage(ctx: PluginContext, reminder_id: str, action: str, content: str | None = None,
                  run_at: str | None = None, daily_time: str | None = None,
                  weekdays: list[int] | None = None, until_date: str | None = None) -> str:
    scheduler, channel_key, err = await _require_ctx(ctx)
    if err:
        return err
    changed = any(value is not None for value in (content, run_at, daily_time, weekdays, until_date))
    try:
        if action == 'skip_next' and not changed:
            result = await scheduler.skip_next(reminder_id, channel_key, actor=await _actor(ctx))
            if result is not None:
                skipped, following = result
                suffix = f"下一次 {_format_time(following)}" if following is not None else "本规则已无后续提醒"
                return f"已跳过 {_format_time(skipped)}，{suffix}"
        elif action == 'update' and changed:
            if content is not None and not content.strip():
                return "提醒内容不能为空"
            timestamp = _parse_run_at(run_at) if run_at is not None else None
            row = await scheduler.update(reminder_id, channel_key, clock=daily_time, weekdays=weekdays,
                                         until=until_date, run_at=timestamp,
                                         content=content.strip()[:200] if content is not None else None,
                                         actor=await _actor(ctx))
            if row is not None:
                return f"已修改提醒（id={reminder_id}）：{_format_rule(row)}，提醒「{row['content']}」"
        else:
            return "update 至少提供一项改动；skip_next 只提供提醒 ID"
    except ValueError as exc:
        return f"操作失败：{exc}"
    if (legacy_key := _legacy_key(ctx)) and any(row['id'] == reminder_id and not row['origin']
                                               for row in await scheduler.list_active(legacy_key)):
        return _LEGACY_DESTINATION
    return "找不到当前会话的有效提醒"


@plugin.tool(
    "reminder_history",
    description="查询当前会话某天的提醒投递记录。问昨天、昨晚或之前的提醒是否发出时用此工具，按语境换算日期。",
    parameters={"type": "object", "properties": {
        "day": {"type": "string", "description": "要查的当地日期 YYYY-MM-DD"},
    }, "required": ["day"], "additionalProperties": False},
)
async def _history(ctx: PluginContext, day: str) -> str:
    scheduler, channel_key, err = await _require_ctx(ctx)
    if err:
        return err
    if not isinstance(day, str):
        return "日期须为有效的 YYYY-MM-DD"
    try:
        start = date.fromisoformat(day.strip())
        end = start + timedelta(days=1)
    except (ValueError, OverflowError):
        return "日期须为有效的 YYYY-MM-DD"
    start_at, end_at = to_ts(datetime.combine(start, day_time.min)), to_ts(datetime.combine(end, day_time.min))
    rows = await scheduler.delivery_history(channel_key, start_at, end_at)
    legacy_key = _legacy_key(ctx)
    if legacy_key:
        rows.extend(await scheduler.delivery_history(legacy_key, start_at, end_at))
        rows.sort(key=lambda row: (-row['scheduled_at'], row['reminder_id']))
    if not rows:
        return f"{day} 没有可核实的投递记录，无法据此判断以前是否发过。"
    states = {"sent": "适配器已确认完整发送", "unknown": "投递结果未知", "failed": "发送前失败",
              "blocked": "会话未允许发送", "skipped": "按请求跳过", "expired": "已过规则截止日，未补发",
              "stale": "已过有效投递时段，未发送"}
    lines = [f"- {row['reminder_id']}｜计划 {_format_time(row['scheduled_at'])}｜{states.get(row['state'], str(row['state']))}｜{row['content']}"
             + (f"｜回执时间 {_format_time(row['recorded_at'])}，平台回执 {row['receipt']}" if row['receipt'] else "")
             for row in rows[:30]]
    if len(rows) > 30:
        lines.append("仅显示该日最近 30 条记录")
    return "提醒投递记录：\n" + "\n".join(lines)


@plugin.command('补发提醒', permission='owner', description='确认原提醒未送达后，手动补发一次')
async def _resend_reminder(ctx: PluginContext, msg, args: str) -> str:
    scheduler, channel_key, err = await _require_ctx(ctx)
    if err:
        return err
    parts = args.split()
    if len(parts) != 2 or parts[1] != '确认':
        return '仅在确认原提醒未收到后补发。用法：/补发提醒 <提醒 ID> 确认'
    if await scheduler.reschedule_unknown_once(channel_key, parts[0], msg.sender_name):
        where = _APP_DESTINATION if _legacy_key(ctx) else '当前会话'
        return f'已登记一次补发，留意{where}。'
    return '没有可补发的记录，或这次提醒已经登记补发。'
