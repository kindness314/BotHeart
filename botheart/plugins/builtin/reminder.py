"""定时提醒插件：LLM 工具 schedule_reminder / list_reminders / cancel_reminder。

时间解析不放在这里：LLM 把「十分钟后」「明早八点」「每天七点」归一化成
结构化参数（delay_minutes / run_at / daily_time），插件只做校验与登记。
实际触发由 core/scheduler.py 的后台循环完成。
"""
from __future__ import annotations

import time
from datetime import datetime

from botheart.plugins.base import BotPlugin, PluginContext

plugin = BotPlugin(
    name="reminder",
    description="定时提醒",
    version="1.0",
    author="BotHeart",
)

_TIME_DESC = "三种时间方式只填一种：delay_minutes（N 分钟后）、run_at（一次性，YYYY-MM-DD HH:MM）、daily_time（每天，HH:MM）"


def _require_ctx(ctx: PluginContext):
    """工具依赖：调度器与当前会话（确定回投通道）。"""
    if ctx.scheduler is None:
        return None, None, "提醒功能还没准备好"
    if ctx.msg is None:
        return None, None, "无法确定当前会话"
    return ctx.scheduler, ctx.msg.channel.key(), None


@plugin.tool(
    "schedule_reminder",
    description=f"设置提醒：到时间后 bot 会在当前会话主动发消息。用户说「X 分钟后/明天 X 点/每天 X 点 提醒我…」时使用。{_TIME_DESC}",
    parameters={
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "提醒内容，如「喝水」「开会」"},
            "delay_minutes": {"type": "integer", "description": "N 分钟后提醒（相对时间），0 表示不用此方式"},
            "run_at": {"type": "string", "description": "一次性提醒的绝对时间，格式 YYYY-MM-DD HH:MM，空串表示不用"},
            "daily_time": {"type": "string", "description": "每日提醒时间，格式 HH:MM，空串表示不用"},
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
) -> str:
    """登记一条提醒；返回给 LLM 的事实文本（由 LLM 组织成人话回复）。"""
    scheduler, channel_key, err = _require_ctx(ctx)
    if err:
        return err
    content = (content or "").strip()
    if not content:
        return "缺少提醒内容"
    # 同会话同内容的提醒只留一条,重复登记时提示已有而非再开一条
    for t in await scheduler.list_active(channel_key):
        if (t.get("content") or "").strip() == content:
            return f"已有一条相同提醒（id={t['id']}），如需改时间请先取消再登记"
    if len(content) > 200:
        content = content[:200]
    # 每通道配额:prompt 注入可批量登记刷屏,20 条足够正常人用
    if len(await scheduler.list_active(channel_key)) >= 20:
        return "本会话提醒太多了（上限 20 条），先清理一些再登记"

    created_by = ctx.msg.sender_name or ctx.msg.sender_id
    modes = sum(bool(x) for x in (delay_minutes, run_at.strip(), daily_time.strip()))
    if modes != 1:
        return f"时间方式必须且只能填一种（{_TIME_DESC}）"

    if delay_minutes:
        if delay_minutes < 1 or delay_minutes > 60 * 24 * 30:
            return "delay_minutes 超出范围（1 分钟 ~ 30 天）"
        ts = time.time() + delay_minutes * 60
        task_id = await scheduler.add_once(channel_key, ts, content, created_by)
        when = datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
        return f"已登记一次性提醒（id={task_id}）：{when} 提醒「{content}」"

    if run_at.strip():
        try:
            ts = datetime.strptime(run_at.strip(), "%Y-%m-%d %H:%M").timestamp()
        except ValueError:
            return "run_at 格式错误，应为 YYYY-MM-DD HH:MM"
        if ts <= time.time():
            return "run_at 是过去的时间，无法登记"
        task_id = await scheduler.add_once(channel_key, ts, content, created_by)
        return f"已登记一次性提醒（id={task_id}）：{run_at.strip()} 提醒「{content}」"

    try:
        datetime.strptime(daily_time.strip(), "%H:%M")
    except ValueError:
        return "daily_time 格式错误，应为 HH:MM"
    task_id = await scheduler.add_daily(channel_key, daily_time.strip(), content, created_by)
    return f"已登记每日提醒（id={task_id}）：每天 {daily_time.strip()} 提醒「{content}」"


@plugin.tool(
    "list_reminders",
    description="列出当前会话中所有进行中的提醒。用户问「我有哪些提醒/闹钟」时使用。",
    parameters={"type": "object", "properties": {}},
)
async def _list(ctx: PluginContext) -> str:
    scheduler, channel_key, err = _require_ctx(ctx)
    if err:
        return err
    rows = await scheduler.list_active(channel_key)
    if not rows:
        return "当前没有进行中的提醒"
    lines = []
    for r in rows:
        if r["kind"] == "once":
            when = datetime.fromtimestamp(r["run_at"]).strftime("%m-%d %H:%M")
            lines.append(f"- {r['id']}｜{when}｜{r['content']}")
        else:
            lines.append(f"- {r['id']}｜每天 {r['time_of_day']}｜{r['content']}")
    return "进行中的提醒：\n" + "\n".join(lines)


@plugin.tool(
    "cancel_reminder",
    description="取消一个提醒。用户说「取消 XX 提醒」时使用；先 list_reminders 找到对应 id。",
    parameters={
        "type": "object",
        "properties": {
            "reminder_id": {"type": "string", "description": "提醒 id（list_reminders 返回的 8 位 id）"},
        },
        "required": ["reminder_id"],
    },
)
async def _cancel(ctx: PluginContext, reminder_id: str = "") -> str:
    scheduler, channel_key, err = _require_ctx(ctx)
    if err:
        return err
    rid = (reminder_id or "").strip()
    if not rid:
        return "缺少 reminder_id"
    ok = await scheduler.cancel(rid, channel_key)
    return f"已取消提醒 {rid}" if ok else f"没找到提醒 {rid}（可能已触发或不属于本会话）"
