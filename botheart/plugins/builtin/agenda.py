"""Private owner agenda. Only explicit requests and confirmed proposals become events."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from botheart.config import settings
from botheart.core.agenda_reminders import RULES_SCHEMA, normalize_rules, rule_occurrences, validate_rule_times
from botheart.core.clock import from_ts, local_tz, now_local
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform

from botheart.ysu.agenda import read as read_campus_agenda
from botheart.ysu.agenda import set_occurrence_override

plugin = BotPlugin('agenda', description='拥有者私聊的私人日程')
ORIGIN = 'personal-agenda'

_TENTATIVE = re.compile(r'可能|也许|不一定|还没定|暂定|要不要|如果|大概|看情况')
_STATEMENT_ONLY = re.compile(r'^\s*(?:安排是|计划是|我打算|听说|好像)')
_WRITE_REQUESTS = {
    'add': re.compile(
        r'(?:(?:请|帮我|给我|请帮我|麻烦|能不能|可以)?\s*'
        r'(?:安排(?:一下)?|记下|记一下|添加|新增|登记|建个?|加个?|新建|创建|设个?|设置|定个?|加上|放进|加到|记到|写入)\s*(?:日程|提醒)?'
        r'|提醒我|记得提醒|帮我提醒|叫我)'
    ),
    'update': re.compile(
        r'(?:改到|改为|改成|移到|挪到|推迟|提前|延后|改期|修改|调整|换成'
        r'|不提醒|不用提醒|别提醒|取消提醒|改提醒|加上提醒|开启提醒)'
    ),
    'cancel': re.compile(
        r'(?:取消|删掉|删除|删了|移除|撤销|去掉|作废|不去了|不上了|不用去了)'
    ),
}
_CHINESE = dict(zip('零〇一二两三四五六七八九', (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
_NUMBER = '0-9零〇一二两三四五六七八九十'


def _tz():
    return local_tz()


def _resolve_agenda_channel(msg: ChatMessage) -> tuple[str | None, str | None]:
    if msg.platform == Platform.COMPANION:
        if msg.paired_qq is None:
            return None, '无法确定配对的 QQ 私聊，请在 App 中检查配对。'
        return msg.paired_qq.key(), None
    return msg.channel.key(), None


_CN_DIGITS = '一二三四五六七八九十百两零〇'
_ORDINAL_TOKENS = re.compile(rf'[0-9]+|[{_CN_DIGITS}]+')
_FILLER_WORDS = re.compile(r'(?:一下|日程|提醒|[的了个])')
_PUNCT_SPACE = re.compile(r'[\s，。！？、,.!?\-—()（）「」《》]+')


def _boundary_contains(needle: str, haystack: str) -> bool:
    """要求带数字/中文序号的标题在目标文本中的实际命中位置保持完整数字边界（R4-10 / R5-06）。"""
    if not needle:
        return False
    prefix = ''
    suffix = ''
    if re.match(r'^[0-9]', needle):
        prefix = r'(?<![0-9])'
    elif re.match(rf'^[{_CN_DIGITS}]', needle):
        prefix = rf'(?<![{_CN_DIGITS}])'
    if re.search(r'[0-9]$', needle):
        suffix = r'(?![0-9])'
    elif re.search(rf'[{_CN_DIGITS}]$', needle):
        suffix = rf'(?![{_CN_DIGITS}])'
    return re.search(prefix + re.escape(needle) + suffix, haystack) is not None


def _title_matches_text(title: str, text: str) -> bool:
    import unicodedata

    clean = unicodedata.normalize('NFKC', title).strip()
    norm_raw_text = unicodedata.normalize('NFKC', text)
    if not clean:
        return False
    if clean == norm_raw_text.strip():
        return True
    # 在任何子串/模糊匹配之前先做完整数字与序号边界校验（含全角数字 NFKC 归一及 零/〇）（R3-17 / R4-10 / R5-06）
    title_nums = set(_ORDINAL_TOKENS.findall(clean))
    text_nums = set(_ORDINAL_TOKENS.findall(norm_raw_text))
    if title_nums and (not text_nums or not title_nums.issubset(text_nums)):
        return False
    if _boundary_contains(clean, norm_raw_text):
        return True
    norm_title = _FILLER_WORDS.sub('', _PUNCT_SPACE.sub('', clean)).lower()
    norm_text = _FILLER_WORDS.sub('', _PUNCT_SPACE.sub('', norm_raw_text)).lower()
    if not norm_title:
        return False
    if _boundary_contains(norm_title, norm_text):
        return True
    if title_nums:
        # 含数字/序号的标题禁止走宽泛二元组模糊匹配，必须满足边界精确命中
        return False
    if len(norm_title) < 2:
        return norm_title in norm_text
    bigrams = {norm_title[i:i + 2] for i in range(len(norm_title) - 1)}
    matched = sum(1 for bg in bigrams if bg in norm_text)
    return matched >= max(1, (len(bigrams) + 1) // 2)


def _number(text: str) -> int:
    if text.isascii() and text.isdigit():
        return int(text)
    if '十' in text:
        first, _, last = text.partition('十')
        return 10 * _CHINESE.get(first, 1) + _CHINESE.get(last, 0)
    return _CHINESE.get(text, -1)


def _time_is_explicit(text: str, value: str, message_at: float) -> bool:
    tz = _tz()
    when = datetime.fromisoformat(value).astimezone(tz)
    today = datetime.fromtimestamp(message_at, tz).date()
    day = when.date()
    date_matches = (
        day.isoformat() in text
        or f'{day.month}月{day.day}日' in text
        or f'{day.month}月{day.day}号' in text
        or f'{day.month:02d}-{day.day:02d}' in text
    )
    relative_patterns = (
        (r'今天', 0),
        (r'明天', 1),
        (r'(?<!大)后天', 2),
        (r'大后天', 3),
    )
    date_matches |= any(
        bool(re.search(pat, text)) and today + timedelta(days=days) == day
        for pat, days in relative_patterns
    )
    weekday = re.search(r'(这|本|下)?(?:周|星期)([一二三四五六日天])', text)
    if weekday:
        target = min('一二三四五六日天'.index(weekday[2]), 6)
        offset = target - today.weekday()
        if weekday[1] == '下':
            offset += 7
        elif weekday[1] is None and offset < 0:
            offset += 7
        date_matches |= today + timedelta(days=offset) == day
    if not date_matches or when.second or when.microsecond:
        return False
    if re.search(rf'(?<!\d)0?{when.hour}:{when.minute:02d}(?!\d)', text):
        return True
    for match in re.finditer(rf'(上午|下午|晚上|中午|凌晨|傍晚)?\s*([{_NUMBER}]+)[点时](半|[{_NUMBER}]+分?)?', text):
        hour = _number(match[2])
        if match[1] in {'下午', '晚上', '中午', '傍晚'} and 0 <= hour < 12:
            hour += 12
        minute = 30 if match[3] == '半' else _number(match[3].removesuffix('分')) if match[3] else 0
        if (hour, minute) == (when.hour, when.minute):
            return True
    return False


def _lead_is_explicit(text: str, minutes: int | None) -> bool:
    if minutes is None:
        return not re.search(r'(?<!不)(?<!别)(?<!取消)提醒', text) or bool(re.search(r'不提醒|不用提醒|别提醒|取消提醒', text))
    if minutes == 0 and re.search(r'准时|到点|到时|开始时', text):
        return True
    for match in re.finditer(
        rf'(?:提前\s*([{_NUMBER}]+|半个?)\s*(?:个)?(分钟|小时|钟头)|([{_NUMBER}]+|半个?)\s*(?:个)?(分钟|小时|钟头)前)',
        text,
    ):
        num_s = match[1] or match[3]
        unit = match[2] or match[4]
        count = 30 if num_s.startswith('半') else _number(num_s) * (1 if unit == '分钟' else 60)
        if count == minutes:
            return True
    return False


def _timestamp(value: str) -> float:
    date = datetime.fromisoformat(value)
    if date.utcoffset() is None:
        raise ValueError('时间须包含时区，例如 2026-12-02T14:00:00+08:00。')
    return date.timestamp()


def _fixed_reminder_at(event: dict) -> float | None:
    if event.get('minutes') is None or not event.get('starts_at'):
        return None
    if event.get('remind_at'):
        return _timestamp(event['remind_at'])
    return _timestamp(event['starts_at']) - event['minutes'] * 60


async def _set_reminders(scheduler, channel: str, events: dict, now: float) -> None:
    reminders = {}
    for event in events.values():
        if event.get('cancelled') or event.get('completed_at') or not event.get('starts_at'):
            continue
        start = _timestamp(event['starts_at'])
        legacy_at = _fixed_reminder_at(event)
        for at, content in rule_occurrences(event, legacy_at).items():
            reminders[f"{event['id']}:rule:{at}"] = (at, content)
        if legacy_at is None:
            continue
        at = legacy_at
        key = f"{event['id']}:{start}:{event['minutes']}"
        if event.get('remind_at'):
            key = f'{key}:{at}'
        action = '截止' if event.get('deadline') else '开始'
        reminders[key] = (at, f"日程「{event['title']}」{event['starts_at']} {action}。")
    valid_until = max((at for at, _ in reminders.values()), default=now) + 120
    await scheduler.replace_source(channel, ORIGIN, reminders, valid_until, now=now)


async def _can_deliver(ctx: PluginContext, key: str) -> bool:
    parts = (key or '').split(':', 2)
    if len(parts) != 3:
        return False
    platform, kind, recipient = parts
    try:
        channel = ChatChannel(platform=Platform(platform), channel_type=ChannelType(kind), channel_id=recipient)
    except ValueError:
        return False
    if channel.channel_type != ChannelType.PRIVATE or (ctx.send_permission and not ctx.send_permission(channel)):
        return False
    sender = 'console_user' if channel.platform == Platform.CONSOLE and recipient == 'console' else recipient
    return await ctx.is_owner(ChatMessage(platform=channel.platform, channel=channel, sender_id=sender, sender_name=''))


@plugin.setup
async def _enable_reminders(ctx: PluginContext) -> None:
    if ctx.scheduler is not None:
        ctx.scheduler.source_permissions[ORIGIN] = lambda key: _can_deliver(ctx, key)


@plugin.teardown
async def _disable_reminders(ctx: PluginContext) -> None:
    if ctx.scheduler is not None:
        ctx.scheduler.source_permissions.pop(ORIGIN, None)


async def _change_campus_event(ctx: PluginContext, channel: str, action: str, event_id: str,
                               title: str, starts_at: str, minutes: int | None) -> dict:
    if channel != settings.ysu_owner_channel:
        raise ValueError('当前会话不能更改燕大来源的个人日程。')
    event = next((item for item in (await read_campus_agenda(ctx.db, channel))['events']
                  if item.get('id') == event_id), None)
    if event is None:
        raise ValueError('找不到该场次，请重新查询我的日程。')
    msg = ctx.msg
    text = msg.raw_text.strip()
    intent = {
        'update': r'(?:改到|改为|改成|移到|挪到|修改|调整|改期|提前|推迟|延后|不提醒|取消提醒|不用提醒)',
        'cancel': r'(?:取消|跳过|移除|删掉|删除|不去了|不上了)',
        'restore': r'(?:恢复|撤销调整|还原)',
    }
    target = re.split(r'改到|改为|改成|移到|推迟到|提前到|挪到', text, maxsplit=1)
    selector = target[0]
    dates = [event.get('school_date'), event.get('date')]
    dated = False
    for date in filter(None, dates):
        day = datetime.fromisoformat(date)
        dated |= any(label in selector for label in (date, date[5:], f'{day.month}月{day.day}日', f'{day.month}月{day.day}号'))
    if (not re.search(intent[action], text) or (event_id not in selector and (not _title_matches_text(event['title'], selector) or not dated))
            or re.search(r'可能|也许|要不要|如果|别把|不要把|不用把|别取消|不要取消|不用取消|不取消|别删|不要删|不用删|别改|不要改|不用改|别移除|不要移除|别撤销|不要撤销|别去掉|不要去掉|别作废|不要作废', text)):
        raise ValueError('请明确给出要改的课程名称和原场次日期，或提供日程编号。')
    changes = None if action == 'restore' else {'cancelled': action == 'cancel'}
    if action == 'update':
        if title:
            raise ValueError('教务课程名称保留校方记录，可更改个人时间和提醒。')
        if starts_at:
            if (_timestamp(starts_at) <= time.time()
                    or not _time_is_explicit(target[-1], starts_at, msg.timestamp)):
                raise ValueError('请明确给出未来的个人日程日期和时间。')
            changes['starts_at'] = from_ts(_timestamp(starts_at)).isoformat()
        if minutes is not None:
            if not (re.search(r'不提醒|取消提醒', text) if minutes == -1 else _lead_is_explicit(text, minutes)):
                raise ValueError('请明确给出这场日程的提醒方式。')
            changes['minutes'] = None if minutes == -1 else minutes
            if minutes == -1:
                changes['reminder_rules'] = []
        if not starts_at and minutes is None:
            raise ValueError('请给出新的时间或提醒方式。')
    changed = await set_occurrence_override(ctx.scheduler, channel, event_id, changes, expected=event)
    return {'event': changed, 'changed': changed != event}


async def read_personal_agenda(db, channel: str) -> dict:
    raw = await db.kv_get(f'agenda:personal:{channel}')
    return json.loads(raw) if raw else {'events': {}, 'pending': {}}


async def save_personal_agenda(db, scheduler, channel: str, state: dict, event: dict, now: float,
                               *, validate_reminder: bool = True) -> None:
    if validate_reminder and not event.get('cancelled') and not event.get('completed_at'):
        at = _fixed_reminder_at(event)
        if at is not None and at <= now:
            raise ValueError('提醒时间已经过去，请换一个提前量。')
    await _set_reminders(scheduler, channel, state['events'], now)
    await db.kv_set(f'agenda:personal:{channel}', json.dumps(state, ensure_ascii=False))


async def change_personal_agenda(db, scheduler, channel: str, action: str, event_id: str,
                                 title: str | None, starts_at: str | None, minutes: int | None,
                                 ends_at: str | None = None, *, preserve_end: bool = False,
                                 preserve_minutes: bool = False, clear_reminders: bool = False,
                                 remind_at: str | None = None, deadline: bool = False,
                                 metadata: dict | None = None) -> dict:
    now = time.time()
    state = await read_personal_agenda(db, channel)
    events = state['events']
    previous = events.get(event_id)
    validate_reminder = True
    if action in ('complete', 'snooze'):
        if previous is None or previous.get('cancelled'):
            raise ValueError('找不到个人日程。')
        if previous.get('completed_at'):
            if action == 'complete':
                return previous
            raise ValueError('这项日程已完成。')
        event = dict(previous)
        if action == 'complete':
            event['completed_at'] = from_ts(now).isoformat()
        else:
            if previous.get('minutes') is None or not remind_at:
                raise ValueError('没有可延后的提醒。')
            at = _timestamp(remind_at)
            event['remind_at'] = from_ts(at).isoformat()
            if event == previous:
                return previous
            if at <= now or at > now + 2 * 86400:
                raise ValueError('新的提醒时间须在未来两天内。')
    elif action == 'cancel':
        if previous is None:
            raise ValueError('找不到个人日程。')
        event = {**previous, 'cancelled': True}
    else:
        if action == 'update' and (previous is None or previous.get('cancelled') or previous.get('completed_at')):
            raise ValueError('找不到可编辑的个人日程。')
        prior = previous if action == 'update' else None
        event = dict(prior or {})
        old_start = event.get('starts_at')
        old_minutes = event.get('minutes')
        title = event.get('title', '') if title is None else title.strip()
        starts_at = old_start if starts_at is None else starts_at
        minutes = None if clear_reminders else old_minutes if preserve_minutes else minutes
        start = _timestamp(starts_at) if starts_at else None
        start_changed = start != (_timestamp(old_start) if old_start else None)
        if not title or (start is not None and start <= now and (start_changed or prior is None)):
            raise ValueError('请输入事项和未来时间。')

        event.update(id=event_id, title=title, minutes=minutes, source='personal')
        if start_changed or prior is None:
            event['starts_at'] = from_ts(start).isoformat() if start is not None else None
        if deadline:
            event['deadline'] = True
        if metadata is not None:
            event['metadata'] = {**(event.get('metadata') or {}), **metadata}
        if clear_reminders:
            event['reminder_rules'] = []
        validate_reminder = prior is None or start_changed or minutes != old_minutes
        if validate_reminder or clear_reminders:
            event.pop('remind_at', None)
        if preserve_end and prior is not None:
            if start_changed and start is not None and old_start and event.get('ends_at'):
                duration = _timestamp(event['ends_at']) - _timestamp(old_start)
                event['ends_at'] = from_ts(start + duration).isoformat()
        elif ends_at is None:
            event.pop('ends_at', None)
        else:
            end = _timestamp(ends_at)
            if start is None or end <= start:
                raise ValueError('结束时间须晚于开始时间。')
            event['ends_at'] = from_ts(end).isoformat()

        if start is None:
            if not event.get('deadline') or minutes is not None or event.get('ends_at'):
                raise ValueError('日期待定的待办不能设置结束时间或提醒。')
            validate_rule_times(event)
        elif start_changed:
            validate_rule_times(event)
        if previous == event:
            return previous
        if action == 'add' and previous is not None:
            raise ValueError('该日程编号已存在。')
    events[event_id] = event
    await save_personal_agenda(db, scheduler, channel, state, event, now, validate_reminder=validate_reminder)
    return event


async def _rule_event(ctx: PluginContext, channel: str, state: dict, event_id: str) -> dict:
    if event_id.startswith('ysu-') and channel == settings.ysu_owner_channel:
        event = next((row for row in (await read_campus_agenda(ctx.db, channel))['events']
                      if row['id'] == event_id), None)
    else:
        event = state['events'].get(event_id)
    if not event or event.get('cancelled') or event.get('completed_at'):
        raise ValueError('找不到可设置提醒的日程，请重新查询。')
    return event


async def _manual_rule_matches(scheduler, channel: str, event: dict, ids: list[str], now: float) -> None:
    if not ids:
        return
    slots = rule_occurrences(event)
    active = {row['id']: row for row in await scheduler.list_active(channel)}
    times = set()
    for task_id in ids:
        row = active.get(task_id)
        if (row is None or row['origin'] or row['kind'] != 'once' or row['run_at'] <= now
                or row['run_at'] not in slots or row['run_at'] in times or event['title'] not in row['content']):
            raise ValueError(f'旧提醒 {task_id} 与该日程或提醒时间不匹配，未迁移。')
        times.add(row['run_at'])


async def _apply_rules(ctx: PluginContext, channel: str, state: dict, proposal: dict, now: float) -> dict:
    previous = proposal['previous']
    event_id = previous['id']
    if await _rule_event(ctx, channel, state, event_id) != previous:
        raise ValueError('日程已变化，请重新确认提醒规则。')
    event = proposal['event']
    if event['reminder_rules'] and not any(at > now for at in rule_occurrences(event)):
        raise ValueError('这些规则没有未来的提醒时间。')
    ids = proposal['migrate_ids']
    await _manual_rule_matches(ctx.scheduler, channel, event, ids, now)
    for task_id in ids:
        if not await ctx.scheduler.cancel(task_id, channel):
            raise ValueError(f'旧提醒 {task_id} 已变化，未迁移。')
    if event_id.startswith('ysu-'):
        event = await set_occurrence_override(ctx.scheduler, channel, event_id,
                                              {'reminder_rules': event['reminder_rules']}, expected=previous)
        await ctx.db.kv_set(f'agenda:personal:{channel}', json.dumps(state, ensure_ascii=False))
    else:
        state['events'][event_id] = event
        await save_personal_agenda(ctx.db, ctx.scheduler, channel, state, event, now, validate_reminder=False)
    return {'event': event, 'changed': event != previous or bool(ids), 'migrated': len(ids)}


async def agenda(ctx: PluginContext, action: str, title: str = '', starts_at: str = '',
                 minutes: int | None = None, event_id: str = '', until: str = '',
                 reminder_rules: list | None = None, migrate_ids: list[str] | None = None) -> dict:
    msg = ctx.msg
    if (msg is None or msg.is_self or msg.trigger != 'message' or msg.platform != msg.channel.platform
            or msg.channel.channel_type != ChannelType.PRIVATE
            or (msg.platform != Platform.CONSOLE and msg.sender_id != msg.channel.channel_id)
            or not await ctx.is_owner(msg) or ctx.scheduler is None):
        return {'error': '私人日程仅可在拥有者私聊中使用。'}
    channel, channel_err = _resolve_agenda_channel(msg)
    if channel_err or not channel:
        return {'error': channel_err or '无法确定当前日程通道。'}
    title = title if isinstance(title, str) else ''
    starts_at = starts_at if isinstance(starts_at, str) else ''
    until = until if isinstance(until, str) else ''
    event_id = event_id if isinstance(event_id, str) else ''
    key = f'agenda:personal:{channel}'
    now = time.time()
    try:
        if minutes is not None and (type(minutes) is not int or not -1 <= minutes <= 10080):
            raise ValueError('提醒提前量须为 0 至 10080 分钟，-1 表示不提醒。')
        if action in {'update', 'cancel', 'restore'} and event_id.startswith('ysu-'):
            return await _change_campus_event(ctx, channel, action, event_id, title, starts_at, minutes)
        async with ctx.db.transaction():
            state = await read_personal_agenda(ctx.db, channel)
            events, pending = state['events'], state['pending']
            if action == 'list':
                first = _timestamp(starts_at) if starts_at else now
                last = _timestamp(until) if until else first + timedelta(days=7).total_seconds()
                if not first < last:
                    raise ValueError('查询结束时间必须晚于起始时间。')
                rows = [row for row in events.values() if not row.get('cancelled') and not row.get('completed_at')
                        and row.get('starts_at') and first <= _timestamp(row['starts_at']) < last]
                todos = [row for row in events.values() if not row.get('cancelled') and not row.get('completed_at')
                         and not row.get('starts_at')]
                result = {}
                if todos:
                    result['todos'] = todos
                if channel == settings.ysu_owner_channel:
                    campus = await read_campus_agenda(ctx.db, channel)
                    undated = []
                    skipped = []
                    for row in campus['events']:
                        when = row.get('starts_at')
                        if row.get('cancelled'):
                            if when and first <= _timestamp(when) < last:
                                skipped.append(row)
                            continue
                        if when and first <= _timestamp(when) < last:
                            rows.append(row)
                        elif not when:
                            undated.append(row)
                    result.update(campus_status=campus['status'], campus_updated_at=campus['updated_at'],
                                  campus_time_pending=undated, skipped_campus_events=skipped)
                return {**result, 'events': sorted(rows, key=lambda row: _timestamp(row['starts_at']))}
            text = msg.raw_text.strip().removeprefix('请，')
            if action == 'rules':
                original = await _rule_event(ctx, channel, state, event_id)
                ids = [] if migrate_ids is None else migrate_ids
                if (not isinstance(ids, list) or len(ids) > 20
                        or any(not isinstance(item, str) or not re.fullmatch(r'[a-f0-9]{8}', item) for item in ids)
                        or len(set(ids)) != len(ids)):
                    raise ValueError('请提供最多 20 个不同的旧一次性提醒编号。')
                event = {**original, 'reminder_rules': normalize_rules(reminder_rules)}
                validate_rule_times(event)
                if event['reminder_rules'] and not any(at > now for at in rule_occurrences(event)):
                    raise ValueError('这些规则没有未来的提醒时间。')
                await _manual_rule_matches(ctx.scheduler, channel, event, ids, now)
                code = uuid5(NAMESPACE_URL, f'botheart:agenda-rules:{channel}:{msg.id}:{event_id}').hex[:12]
                state['pending'] = {key: value for key, value in pending.items() if now - value['created_at'] <= 86400}
                proposal = state['pending'].setdefault(code, {'created_at': now, 'event': event,
                                                               'previous': original, 'migrate_ids': ids})
                await ctx.db.kv_set(key, json.dumps(state, ensure_ascii=False))
                return {'proposal': proposal['event'], 'confirmation': code, 'migrate_ids': proposal['migrate_ids'],
                        'changed': False, 'instruction': f'请展示规则和将迁移的旧提醒，请本人发送「确认日程 {code}」。'}
            if action == 'confirm':
                active_pending = {k: v for k, v in pending.items() if now - v['created_at'] <= 86400}
                if not event_id and re.fullmatch(r'(?:/)?确认日程[。！!]?', text) and len(active_pending) == 1:
                    event_id = next(iter(active_pending))
                if not event_id or not (
                    re.fullmatch(rf'(?:/)?(?:确认日程|确认)\s+{re.escape(event_id)}[。！!]?', text)
                    or (re.fullmatch(r'(?:/)?确认日程[。！!]?', text) and len(active_pending) == 1 and event_id in active_pending)
                ):
                    raise ValueError('请由本人明确发送「确认日程 编号」。')
                if event_id in events and not events[event_id].get('cancelled'):
                    return {'event': events[event_id], 'changed': False}
                proposal = pending.get(event_id)
                if not proposal or now - proposal['created_at'] > 86400:
                    raise ValueError('找不到待确认日程，或它已过期。')
                if 'previous' in proposal:
                    del pending[event_id]
                    return await _apply_rules(ctx, channel, state, proposal, now)
                event = proposal['event']
                if _timestamp(event['starts_at']) <= now:
                    raise ValueError('日程时间已过，请重新登记。')
                events[event_id] = event
                del pending[event_id]
            elif action == 'add':
                title = title.strip()
                if not title or len(title) > 200 or not starts_at or _timestamp(starts_at) <= now:
                    raise ValueError('请提供 1 至 200 字的事项及未来的完整时间。')
                starts_at = from_ts(_timestamp(starts_at)).isoformat()
                event_id = uuid5(NAMESPACE_URL, f'botheart:agenda:{channel}:{msg.id}:{title}:{starts_at}').hex[:12]
                if event_id in events:
                    return {'event': events[event_id], 'changed': False}
                for previous in events.values():
                    if not previous.get('cancelled') and (previous['title'], previous['starts_at']) == (title, starts_at):
                        return {'event': previous, 'changed': False}
                event = {'id': event_id, 'title': title, 'starts_at': starts_at,
                         'minutes': None if minutes == -1 else minutes, 'source': 'personal'}
                direct = (bool(_WRITE_REQUESTS[action].search(text))
                          and not _STATEMENT_ONLY.match(text)
                          and _title_matches_text(title, text)
                          and _time_is_explicit(text, starts_at, msg.timestamp)
                          and not _TENTATIVE.search(text)
                          and _lead_is_explicit(text, event['minutes']))
                if not direct:
                    state['pending'] = {code: item for code, item in pending.items()
                                        if now - item['created_at'] <= 86400}
                    if event_id in state['pending']:
                        event = state['pending'][event_id]['event']
                    else:
                        state['pending'][event_id] = {'created_at': now, 'event': event}
                        await ctx.db.kv_set(key, json.dumps(state, ensure_ascii=False))
                    return {'proposal': event, 'confirmation': event_id, 'changed': False,
                            'instruction': f'尚未登记。请展示事项、时间、提醒设置，并请本人发送「确认日程 {event_id}」（如仅此一条也可直接发「确认日程」）。'}
                events[event_id] = event
            elif action in ('update', 'cancel'):
                if (
                    not _WRITE_REQUESTS[action].search(text)
                    or _TENTATIVE.search(text)
                    or re.search(
                        r'别把|不要把|不用把|别取消|不要取消|不用取消|不取消|别删|不要删|不用删|别改|不要改|不用改|别移除|不要移除|别撤销|不要撤销|别去掉|不要去掉|别作废|不要作废',
                        text,
                    )
                ):
                    raise ValueError('请先确认本人明确要求修改或取消该日程。')
                event = events.get(event_id)
                if not event or event.get('cancelled') or event.get('completed_at'):
                    raise ValueError('找不到可修改的私人日程。')
                if event_id not in text and not _title_matches_text(event['title'], text):
                    raise ValueError('请明确说出要修改或取消的日程名称。')
                if action == 'cancel':
                    event['cancelled'] = True
                else:
                    starts_at = starts_at or event['starts_at']
                    if not starts_at or _timestamp(starts_at) <= now or len(title.strip()) > 200:
                        raise ValueError('请提供未来的完整时间和有效事项。')
                    new_start = from_ts(_timestamp(starts_at)).isoformat()
                    new_minutes = event['minutes'] if minutes is None else None if minutes == -1 else minutes
                    new_title = title.strip() or event['title']
                    if new_start != event['starts_at'] and not _time_is_explicit(text, starts_at, msg.timestamp):
                        raise ValueError('请明确给出改期后的日期和时间。')
                    if new_title != event['title'] and not _title_matches_text(new_title, text):
                        raise ValueError('请明确给出新的事项名称。')
                    if new_minutes != event['minutes'] and not (
                        re.search(r'不提醒|不用提醒|别提醒|取消提醒', text) if new_minutes is None else _lead_is_explicit(text, new_minutes)
                    ):
                        raise ValueError('请明确给出新的提醒时间。')
                    clear_rules = minutes == -1 and bool(event.get('reminder_rules'))
                    if clear_rules and not re.search(r'不提醒|不用提醒|别提醒|取消提醒', text):
                        raise ValueError('请明确要求取消日程提醒。')
                    if not clear_rules and (new_start, new_minutes, new_title) == (event['starts_at'], event['minutes'], event['title']):
                        return {'event': event, 'changed': False}
                    if clear_rules:
                        event['reminder_rules'] = []
                    elif event.get('reminder_rules') and new_start != event['starts_at']:
                        validate_rule_times({**event, 'starts_at': new_start})
                    if event.get('ends_at') and new_start != event['starts_at']:
                        duration = _timestamp(event['ends_at']) - _timestamp(event['starts_at'])
                        event['ends_at'] = from_ts(_timestamp(new_start) + duration).isoformat()
                    if new_start != event['starts_at'] or new_minutes != event['minutes']:
                        event.pop('remind_at', None)
                    event.update(starts_at=new_start, minutes=new_minutes, title=new_title)
            else:
                raise ValueError('未知的日程操作。')
            await save_personal_agenda(ctx.db, ctx.scheduler, channel, state, event, now)
            return {'event': event, 'changed': True}
    except (ValueError, OverflowError) as exc:
        return {'error': str(exc)}


@plugin.tool(
    'agenda',
    description=('拥有者私人日程。list 查询，add 登记或生成待确认草稿，update 改期或改提醒，cancel 跳过，restore 恢复校方场次，confirm 确认草稿。'
                 '燕大来源的个人日程用 list 返回的 ysu- 场次 ID 编辑，学校课表和 school_starts_at 始终只读；修改个人时间、提醒或跳过不会改学校数据。'
                 'rules 为已有日程设置一组相对日程日期的提醒（含倒计时和当天出门）；须展示规则与迁移清单，等待本人确认。'
                 '日程提醒不要拆成逐日手动提醒。场次有歧义或当前消息未明确交代时先询问。只有工具成功落库后才确认已改。'),
    parameters={'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['list', 'add', 'update', 'cancel', 'restore', 'confirm', 'rules']},
        'title': {'type': 'string'},
        'starts_at': {'type': 'string', 'description': 'ISO 8601，带时区；list 时是查询起点'},
        'until': {'type': 'string', 'description': '仅 list，查询终点，默认 7 天'},
        'minutes': {'type': 'integer', 'description': '提前几分钟；-1 表示取消提醒，省略表示不设置或保留'},
        'event_id': {'type': 'string', 'description': '日程 ID 或用户实际输入的确认编号'},
        'reminder_rules': RULES_SCHEMA,
        'migrate_ids': {'type': 'array', 'items': {'type': 'string'}, 'description': '仅 rules，明确选择迁移的同事项同时间旧一次性提醒 ID'},
    }, 'required': ['action'], 'additionalProperties': False},
)
async def agenda_tool(ctx: PluginContext, action: str, **kwargs) -> str:
    return json.dumps(await agenda(ctx, action, **kwargs), ensure_ascii=False)


@plugin.on_message(pattern=r'^\s*/?确认日程(?:\s|$|[。！!])', priority=60)
async def confirm_message(ctx: PluginContext, msg: ChatMessage) -> str | None:
    if msg.is_self or msg.trigger != 'message' or msg.channel.channel_type != ChannelType.PRIVATE or not await ctx.is_owner(msg):
        return None
    match = re.fullmatch(r'\s*/?确认日程(?:\s+([a-f0-9]{12}))?[。！!]?\s*', msg.raw_text)
    if not match:
        return '请发送「确认日程 编号」（如仅有一条待确认日程也可直接发送「确认日程」）。'
    result = await agenda(ctx, 'confirm', event_id=match[1] or '')
    if 'error' in result:
        return result['error']
    event = result['event']
    if 'migrated' in result:
        return f"已更新「{event['title']}」的日程提醒规则，迁移 {result['migrated']} 条旧提醒。"
    reminder = '不提醒' if event['minutes'] is None else f"提前 {event['minutes']} 分钟提醒"
    return f"已登记「{event['title']}」{event['starts_at']}，{reminder}。"


_REMINDER_COMMAND = re.compile(
    r'\A\s*(?:完成日程\s+(\S.{0,200}?)|(\S.{0,200}?)(?:已经)?(?:交了|做完了)|延后提醒\s+(\S.{0,200}?\S|\S)\s+(30分钟|明天))[。！!]?\s*\Z'
)


@plugin.on_message(pattern=_REMINDER_COMMAND.pattern, priority=60)
async def personal_reminder_message(ctx: PluginContext, msg: ChatMessage) -> str | None:
    if (msg.is_self or msg.trigger != 'message' or msg.channel.channel_type != ChannelType.PRIVATE
            or msg.platform != msg.channel.platform
            or (msg.platform != Platform.CONSOLE and msg.sender_id != msg.channel.channel_id)
            or not await ctx.is_owner(msg) or ctx.scheduler is None):
        return None
    match = _REMINDER_COMMAND.fullmatch(msg.raw_text)
    if match is None:
        return None
    target = next(value.strip() for value in match.groups()[:3] if value is not None)
    channel, channel_err = _resolve_agenda_channel(msg)
    if channel_err or not channel:
        return channel_err
    async with ctx.db.transaction():
        state = await read_personal_agenda(ctx.db, channel)
        active = [
            event for event in state['events'].values()
            if not event.get('cancelled') and not event.get('completed_at')
        ]
        # 优先精确 ID / 完整标题匹配，避免模糊匹配误伤同类日程
        matches = [event for event in active if target in (event['id'], event['title'])]
        if not matches:
            matches = [event for event in active if _title_matches_text(event['title'], target)]
        if not matches:
            return None if match[2] else '找不到待处理的个人日程。'
        if len(matches) != 1:
            return '有多条同名日程，请用日程编号指定。'
        now = now_local()
        at = now + (timedelta(days=1) if match[4] == '明天' else timedelta(minutes=30))
        try:
            event = await change_personal_agenda(ctx.db, ctx.scheduler, channel,
                'snooze' if match[4] else 'complete', matches[0]['id'], '', '', None, remind_at=at.isoformat())
        except ValueError as exc:
            return str(exc)
    if match[4]:
        return f"「{event['title']}」的提醒已延后至 {at:%m月%d日 %H:%M}，日程时间保留。"
    return f"「{event['title']}」已完成，后续提醒已取消。"
