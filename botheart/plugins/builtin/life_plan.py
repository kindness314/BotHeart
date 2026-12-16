"""Private life commands over the existing agenda and reminder scheduler."""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from datetime import date, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from botheart.life import (ZONE, WINDOW, active_events, brief_text, build_rich_brief,
                           early_class_warning, free_slots, local_text,
                           occupied_intervals, read_busy, timestamp)
from botheart.logging import get_logger
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.plugins.builtin.agenda import _can_deliver, change_personal_agenda
from botheart.schemas.message import ChannelType, ChatMessage, Platform

plugin = BotPlugin('life_plan', description='拥有者私聊的生活待办、忙闲、晨晚简报和出门计划')
log = get_logger(__name__)
ORIGIN = 'life-brief'
ORIGIN_MORNING = 'life-morning-brief'
KEY = 'life:brief:'
MORNING_KEY = 'life:morning-brief:'
_briefs = None
_HELP = '''/生活 待办
/生活 添加待办 YYYY-MM-DD HH:MM 提前分钟 事项（不提醒填 -）
/生活 添加待办 - 买洗衣液（无截止时间）
/生活 空档 明天 13:00 18:00 60
/生活 晨报 / /生活 晚报 / /生活 简报 明天
/生活 晨报开启 [07:30] 或 /生活 晨报关闭
/生活 简报开启 21:30 或 /生活 简报关闭
/生活 出门 YYYY-MM-DD HH:MM 路程分钟 预留分钟 目的地
把「出门」改成「登记出门」确认登记。时间均为北京时间。'''


def _qq(key):
    return key.startswith(('qqbot:private:', 'qq:private:'))


async def _allowed(ctx, channel):
    return _qq(channel) and await ctx.db.kv_get(channel) == '0' and await _can_deliver(ctx, channel)


def _date(value, today):
    if value in ('今天', '明天', '后天'):
        return today + timedelta(days=('今天', '明天', '后天').index(value))
    return date.fromisoformat(value)


def _clock(day, value):
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value):
        raise ValueError('请填写 HH:MM 格式的北京时间。')
    return datetime.fromisoformat(f'{day.isoformat()}T{value}').replace(tzinfo=ZONE)


def _minutes(value, low, high):
    if not re.fullmatch(r'[0-9]{1,5}', value) or not low <= int(value) <= high:
        raise ValueError(f'分钟数须在 {low} 至 {high} 之间。')
    return int(value)


async def _add(ctx, msg, title, start, minutes, *, end=None, deadline=False):
    if ctx.scheduler is None:
        raise ValueError('日程提醒服务暂不可用。')
    if not 1 <= len(title) <= 200:
        raise ValueError('事项须为 1 至 200 字。')
    channel = msg.channel.key()
    stamp = start.isoformat() if start else ''
    stable_id = uuid5(NAMESPACE_URL, f'botheart:life:{channel}:{msg.id}:{title}:{stamp}').hex
    async with ctx.db.transaction():
        return await change_personal_agenda(ctx.db, ctx.scheduler, channel, 'add', stable_id, title,
            stamp, minutes, end.isoformat() if end else None, deadline=deadline)


async def _busy(ctx, channel, now, events):
    snapshot = await read_busy(ctx.db, channel, now)
    intervals = list(occupied_intervals(events))
    if snapshot:
        intervals += snapshot['intervals']
    return intervals, snapshot


def _scope_note(snapshot, campus, until):
    if snapshot and until <= snapshot['until']:
        note = f"系统日历忙闲来自 {local_text(snapshot['at'])} 的手动同步。"
    else:
        note = '此范围缺少完整的系统日历忙闲快照。'
    if campus and campus['status'] != 'current':
        note += ' 教务日程尚未确认是最新版本。'
    return note


async def _run(ctx, msg, args, now):
    words = args.split()
    channel = msg.channel.key()
    today = datetime.fromtimestamp(now, ZONE).date()
    if not words or words[0] in ('help', '帮助'):
        return _HELP
    action = words[0]
    if action == '添加待办':
        if len(words) > 2 and words[1] == '-':
            event = await _add(ctx, msg, args.split(maxsplit=2)[2], None, None, deadline=True)
            return f"已登记待办「{event['title']}」。编号 {event['id']}"
        parts = args.split(maxsplit=4)
        if len(parts) != 5:
            return _HELP
        _, day, clock, lead, title = parts
        start = _clock(_date(day, today), clock)
        event = await _add(ctx, msg, title, start, None if lead == '-' else _minutes(lead, 0, 10080), deadline=True)
        return f"已登记待办「{event['title']}」，{local_text(int(start.timestamp()))} 截止。编号 {event['id']}"
    if action in ('简报开启', '简报关闭'):
        if ctx.scheduler is None:
            raise ValueError('日程提醒服务暂不可用。')
        if action == '简报开启' and len(words) != 2 or action == '简报关闭' and len(words) != 1:
            return _HELP
        async with ctx.db.transaction():
            if action == '简报开启':
                clock = _clock(today, words[1]).strftime('%H:%M')
                await ctx.db.kv_set(KEY + channel, clock)
                await ctx.scheduler.replace_source(channel, ORIGIN, {}, now, now=now)
                return f'晚间明日简报（含早八预警）已开启，每天 {clock} 检查并发送。'
            await ctx.db.execute('DELETE FROM kv WHERE key=?', (KEY + channel,))
            await ctx.scheduler.replace_source(channel, ORIGIN, {}, now, now=now)
            return '已关闭明日简报。'
    if action in ('晨报开启', '晨报关闭'):
        if ctx.scheduler is None:
            raise ValueError('日程提醒服务暂不可用。')
        if action == '晨报开启' and len(words) > 2 or action == '晨报关闭' and len(words) != 1:
            return _HELP
        async with ctx.db.transaction():
            if action == '晨报开启':
                clock = _clock(today, words[1] if len(words) == 2 else '07:30').strftime('%H:%M')
                await ctx.db.kv_set(MORNING_KEY + channel, clock)
                await ctx.scheduler.replace_source(channel, ORIGIN_MORNING, {}, now, now=now)
                return f'晨间一屏简报已开启，每天 {clock} 发送今日课表、待办、任务板与自动化状态。'
            await ctx.db.execute('DELETE FROM kv WHERE key=?', (MORNING_KEY + channel,))
            await ctx.scheduler.replace_source(channel, ORIGIN_MORNING, {}, now, now=now)
            return '已关闭晨间简报。'
    if action == '晨报' and len(words) == 1:
        return await build_rich_brief(ctx.db, channel, today, now, mode='morning') or f'{today:%m月%d日}暂无安排。'
    if action == '晚报' and len(words) == 1:
        tomorrow = today + timedelta(days=1)
        return await build_rich_brief(ctx.db, channel, tomorrow, now, mode='evening') or f'{tomorrow:%m月%d日}暂无安排。'
    events, campus = await active_events(ctx.db, channel)
    if action == '待办' and len(words) == 1:
        tasks = [row for row in events if row.get('deadline')]
        if not tasks:
            return '没有未完成的生活待办。'
        lines = []
        for row in tasks[:15]:
            due = timestamp(row['starts_at']) if row.get('starts_at') else None
            prefix = '无截止时间' if due is None else f"{'已到期 · ' if due <= now else ''}{local_text(due)} 截止"
            lines.append(f"{prefix} · {row['title']}\n编号 {row['id']}")
        return '\n'.join(lines) + ('\n仅显示前 15 项。' if len(tasks) > 15 else '')
    if action == '简报' and len(words) <= 2:
        day = _date(words[1], today) if len(words) == 2 else today + timedelta(days=1)
        mode = 'evening' if day > today else 'morning'
        return await build_rich_brief(ctx.db, channel, day, now, mode=mode) or f'{day:%m月%d日}暂无安排。'
    if action == '空档' and len(words) == 5:
        day = _date(words[1], today)
        first, last = (int(_clock(day, value).timestamp()) for value in words[2:4])
        duration = _minutes(words[4], 5, 720) * 60
        if last <= max(now, first) or last > now + WINDOW:
            raise ValueError('请指定接下来 7 天内的有效时间范围。')
        intervals, snapshot = await _busy(ctx, channel, now, events)
        covered = min(last, snapshot['until']) if snapshot else last
        slots = free_slots(max(first, now), covered, duration, intervals) if covered > max(first, now) else []
        suggested = '\n'.join(f'{local_text(start)}–{datetime.fromtimestamp(end, ZONE):%H:%M}' for start, end in slots)
        return (suggested or '已查范围内没有确认的空档。') + '\n' + _scope_note(snapshot, campus, last)
    if action in ('出门', '登记出门'):
        parts = args.split(maxsplit=5)
        if len(parts) != 6:
            return _HELP
        _, day, clock, travel, buffer, destination = parts
        arrival = _clock(_date(day, today), clock)
        depart = arrival - timedelta(minutes=_minutes(travel, 1, 720) + _minutes(buffer, 0, 360))
        first, last = int(depart.timestamp()), int(arrival.timestamp())
        if not now < first < last <= now + WINDOW:
            raise ValueError('出门和到达时间须在接下来 7 天内。')
        intervals, snapshot = await _busy(ctx, channel, now, events)
        conflict = any(start < last and end > first for start, end in intervals)
        summary = f'去{destination}，建议 {local_text(first)} 出门，{local_text(last)} 前到达。路程 {travel} 分钟，预留 {buffer} 分钟。'
        if conflict:
            return summary + '\n这段时间与已有安排重叠，请调整。\n' + _scope_note(snapshot, campus, last)
        if action == '出门':
            return summary + '\n' + _scope_note(snapshot, campus, last) + '\n确认后发送 /生活 登记出门 ' + ' '.join(parts[1:])
        await _add(ctx, msg, f'出门去{destination}', depart, 0, end=arrival)
        return summary + '\n已登记，到出门时间提醒。'
    return _HELP


@plugin.command('life', aliases=('生活',), description='生活待办、空档、简报和出门计划', permission='owner')
async def command(ctx: PluginContext, msg: ChatMessage, args: str) -> None:
    if (ctx.msg is not msg or msg.is_self or msg.trigger != 'message' or msg.platform != msg.channel.platform
            or msg.platform not in (Platform.QQ, Platform.QQBOT) or msg.channel.channel_type != ChannelType.PRIVATE
            or msg.sender_id != msg.channel.channel_id or not await ctx.is_owner(msg)):
        return
    try:
        text = await _run(ctx, msg, args, int(time.time()))
    except (ValueError, OverflowError) as error:
        text = str(error)
    if await ctx.is_owner(msg):
        await ctx.reply(msg, text)


@plugin.tool(
    'life_daily_brief',
    description=('只读查询拥有者今日或明日的一屏综合简报，融合燕大课表、私人日程与待办、任务板未完成任务、'
                 '抖音/AnyRouter 自动化状态，以及次日早八预警。适合回答「今天有什么安排」「明天有早八吗」「看看晨报/晚报」。'),
    parameters={'type': 'object', 'properties': {
        'day': {'type': 'string', 'enum': ['today', 'tomorrow'], 'description': 'today 查今日晨报，tomorrow 查明日安排与早八预警'},
    }, 'additionalProperties': False},
)
async def daily_brief_tool(ctx: PluginContext, day: str = 'today') -> str:
    msg = ctx.msg
    if (
        msg is None
        or msg.is_self
        or msg.channel.channel_type != ChannelType.PRIVATE
        or msg.platform != msg.channel.platform
        or (msg.platform.value not in ('console', 'companion') and msg.sender_id != msg.channel.channel_id)
        or not await ctx.is_owner(msg)
    ):
        return json.dumps({'error': '仅拥有者私聊可查看个人综合简报。'}, ensure_ascii=False)
    if msg.platform == Platform.COMPANION:
        if msg.paired_qq is None:
            return json.dumps({'error': '伴侣端未关联 QQ 私聊。'}, ensure_ascii=False)
        channel = msg.paired_qq.key()
    else:
        channel = msg.channel.key()
    now = int(time.time())
    today = datetime.fromtimestamp(now, ZONE).date()
    target = today + timedelta(days=1) if day == 'tomorrow' else today
    mode = 'evening' if day == 'tomorrow' else 'morning'
    events, _ = await active_events(ctx.db, channel)
    early = early_class_warning(events, target)
    brief = await build_rich_brief(ctx.db, channel, target, now, mode=mode)
    return json.dumps({
        'date': target.isoformat(),
        'mode': mode,
        'has_early_class': early is not None,
        'early_class': early,
        'brief': brief or f'{target:%m月%d日}暂无安排。',
    }, ensure_ascii=False)


async def _prepare_briefs(ctx, now):
    local = datetime.fromtimestamp(now, ZONE)
    schedules = (
        (KEY, ORIGIN, 1, 'evening'),
        (MORNING_KEY, ORIGIN_MORNING, 0, 'morning'),
    )
    for prefix, origin, day_offset, mode in schedules:
        rows = await ctx.db.query("SELECT key,value FROM kv WHERE key LIKE ?", (f'{prefix}%',))
        for row in rows:
            channel = row['key'][len(prefix):]
            if not await _allowed(ctx, channel):
                continue
            # 检查今天与次日，确保 00:00 这类跨午夜计划时间也能在 23:55–23:59 被准备并触发
            matched_scheduled = None
            for shift in (0, 1):
                try:
                    candidate = _clock(local.date() + timedelta(days=shift), row['value'])
                except ValueError:
                    log.warning('跳过格式损坏的简报时间配置：%s=%r', row['key'], row['value'])
                    matched_scheduled = None
                    break
                at_candidate = int(candidate.timestamp())
                if now < at_candidate <= now + 300:
                    matched_scheduled = (candidate, at_candidate)
                    break
            if matched_scheduled is None:
                continue
            scheduled, at = matched_scheduled
            run_date = scheduled.date()
            target_day = run_date + timedelta(days=day_offset)
            async with ctx.db.transaction():
                if await ctx.db.kv_get(row['key']) != row['value']:
                    continue
                text = await build_rich_brief(ctx.db, channel, target_day, now, mode=mode)
                reminders = {run_date.isoformat(): (at, text)} if text else {}
                await ctx.scheduler.replace_source(channel, origin, reminders, at + 120, now=now)


async def _brief_loop(ctx):
    while True:
        try:
            await _prepare_briefs(ctx, int(time.time()))
        except Exception:
            log.exception('生活简报刷新失败')
        await asyncio.sleep(30)


@plugin.setup
async def _start(ctx):
    global _briefs
    if _briefs is not None and not _briefs.done():
        _briefs.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _briefs
        _briefs = None
    if ctx.scheduler is not None:
        ctx.scheduler.source_permissions[ORIGIN] = lambda channel: _allowed(ctx, channel)
        ctx.scheduler.source_permissions[ORIGIN_MORNING] = lambda channel: _allowed(ctx, channel)
        _briefs = asyncio.create_task(_brief_loop(ctx))


@plugin.teardown
async def _stop(ctx):
    global _briefs
    if ctx.scheduler is not None:
        ctx.scheduler.source_permissions.pop(ORIGIN, None)
        ctx.scheduler.source_permissions.pop(ORIGIN_MORNING, None)
    if _briefs is not None:
        _briefs.cancel()
        await asyncio.gather(_briefs, return_exceptions=True)
        _briefs = None
