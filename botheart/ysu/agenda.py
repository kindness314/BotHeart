"""Persist owner-scoped campus events and project their reminders atomically."""
from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from datetime import date, datetime
from uuid import NAMESPACE_URL, uuid5

from botheart.core.agenda_reminders import rule_occurrences
from botheart.core.clock import from_ts
from botheart.ysu.reminders import FRESH_SECONDS, ORIGIN as LEGACY_ORIGIN, match_course
from botheart.ysu.timetable import CAMPUS_TZ

PERSONAL_ORIGIN = 'ysu-personal-agenda'
ORIGIN = 'ysu-agenda'
_ONLINE = {'概率论与数理统计B': 1, '大学物理BⅡ': 2}


def _key(channel: str) -> str:
    return f'agenda:ysu:{channel}'


async def read(db, channel: str) -> dict:
    raw = await db.kv_get(_key(channel))
    state = json.loads(raw) if raw else {'status': 'unsynced', 'events': [], 'updated_at': 0}
    if state['status'] == 'current' and time.time() - state['updated_at'] > FRESH_SECONDS:
        state['status'] = 'stale'
    return state


def _decode(raw: str) -> tuple[str, list[dict], list[dict]]:
    value = json.loads(raw)
    if (not isinstance(value, dict) or value.get('version') != 1
            or not isinstance(value.get('term'), str) or not re.fullmatch(r'\d{4}-\d{4}-[12]', value['term'])
            or not isinstance(value.get('events'), list) or len(value['events']) > 500):
        raise ValueError('教务快照不完整。')
    rows = {}
    for event in value['events']:
        if (not isinstance(event, dict) or not isinstance(event.get('title'), str) or not event['title']
                or not isinstance(event.get('location'), str) or event.get('kind') not in {'lecture', 'lab', 'exam'}):
            raise ValueError('教务日程格式无效。')
        stamp = event.get('starts_at')
        starts = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
        if starts is not None and starts.utcoffset() is None:
            raise ValueError('教务时间缺少时区。')
        if stamp is not None and starts is None:
            raise ValueError('教务时间无效。')
        if event['kind'] != 'exam' and (starts is None or not isinstance(event.get('code'), str)
                or not event['code'] or type(event.get('week')) is not int or not 1 <= event['week'] <= 60):
            raise ValueError('课程时间或编号不完整。')
        day = event.get('date')
        if day is not None:
            date.fromisoformat(day)
        if starts is not None:
            local = starts.astimezone(CAMPUS_TZ)
            event = {**event, 'starts_at': local.isoformat(), 'date': local.date().isoformat()}
        rows[(event['kind'], event.get('code', event['title']), event.get('date'), event.get('starts_at'), event['location'])] = event
    periods = value.get('periods', [])
    clock = r'(?:[01]\d|2[0-3]):[0-5]\d'
    if (not isinstance(periods, list) or len(periods) > 48 or any(
            not isinstance(row, dict) or type(row.get('number')) is not int or not 1 <= row['number'] <= 48
            or any(not isinstance(row.get(key), str) or not re.fullmatch(clock, row[key]) for key in ('start', 'end'))
            or row['start'] >= row['end'] for row in periods)):
        raise ValueError('教务节次格式无效。')
    return value['term'], sorted(rows.values(), key=lambda event: (event.get('date') or '9999', event.get('starts_at') or '', event['title'])), periods


def _has_manual_reminder(rows: list[dict], event: dict, starts: datetime, at: float) -> bool:
    local = from_ts(at)
    for row in rows:
        if row['origin'] or event['title'] not in row['content'] or starts.strftime('%H:%M') not in row['content']:
            continue
        if row['kind'] == 'once' and row['run_at'] == at:
            return True
        if row['kind'] not in {'daily', 'recurring'} or row['time_of_day'] != local.strftime('%H:%M'):
            continue
        if row['run_at'] and at < row['run_at']:
            continue
        if row['until_date'] and row['until_date'] < local.date().isoformat():
            continue
        if row['kind'] == 'daily' or str(local.isoweekday()) in row['weekdays']:
            return True
    return False


def _occurrence_id(term: str, event: dict) -> str:
    identity = (term, event['kind'], event.get('code', event['title']),
                event.get('school_date', event.get('date')),
                event.get('school_starts_at', event.get('starts_at')))
    return 'ysu-' + uuid5(NAMESPACE_URL, repr(identity)).hex[:16]


async def refresh(scheduler, channel: str, raw: str) -> dict:
    db = scheduler.db
    try:
        term, rows, periods = _decode(raw)
    except (TypeError, ValueError) as exc:
        await mark_failed(db, channel)
        raise ValueError('教务同步失败，保留上次成功的日程。') from exc
    now = time.time()
    async with db.transaction():
        prior = await read(db, channel)
        if prior.get('term') == term:
            incoming = {_occurrence_id(term, event) for event in rows}
            overrides = dict(prior.get('occurrence_overrides', {}))
            old_exams = defaultdict(list)
            new_exams = defaultdict(list)
            for events, index in ((prior['events'], old_exams), (rows, new_exams)):
                for event in events:
                    if event['kind'] == 'exam':
                        index[event.get('code') or event['title']].append(event)
            for key, old in old_exams.items():
                new = new_exams[key]
                if len(old) != 1 or len(new) != 1:
                    continue
                old_id, new_id = old[0]['id'], _occurrence_id(term, new[0])
                old_override = overrides.get(old_id, {})
                if (old_id in incoming or 'reminder_rules' not in old_override
                        or 'starts_at' in old_override):
                    continue
                overrides[new_id] = {**old_override, **overrides.get(new_id, {})}
                del overrides[old_id]
            rows.extend({**event, 'school_removed': True} for event in prior['events']
                        if (event.get('id') in overrides and event['id'] not in incoming
                            and 'starts_at' in overrides[event['id']] and event.get('starts_at')
                            and datetime.fromisoformat(event['starts_at']).timestamp() > now))
        state = {**prior, 'status': 'current', 'updated_at': now, 'term': term, 'events': rows}
        if prior.get('term') == term:
            state['occurrence_overrides'] = overrides
        state['periods'] = periods
        return await _project(scheduler, channel, state, prior, now)


async def _project(scheduler, channel: str, state: dict, prior: dict, now: float) -> dict:
    active = await scheduler.list_active(channel)
    ordinals = defaultdict(int)
    reminders = {}
    personal_reminders = {}
    covered = 0
    rows, term = state['events'], state['term']
    paused = state.get('paused_courses', {}).get(term, [])
    excluded = state.get('excluded_courses', {}).get(term, [])
    for event in rows:
        school_start = event.setdefault('school_starts_at', event.get('starts_at'))
        school_date = event.setdefault('school_date', event.get('date'))
        event_id = event['id'] = _occurrence_id(term, event)
        override = state.get('occurrence_overrides', {}).get(event_id, {})
        start_value = override.get('starts_at', school_start)
        event['starts_at'] = start_value
        event['date'] = datetime.fromisoformat(start_value).date().isoformat() if start_value else school_date
        event['cancelled'] = override.get('cancelled', False)
        event['source'] = 'ysu'
        event['attendance'] = 'unknown'
        event['minutes'] = None
        ordinal = 0
        if event.get('school_removed'):
            event['attendance'] = event.get('school_attendance', 'unknown')
            event['reminder_paused'] = event.get('code') in paused
            event['cancelled'] = event['cancelled'] or event.get('code') in excluded
            if event['attendance'] == 'offline' and not event['reminder_paused']:
                event['minutes'] = 20
        elif event['kind'] != 'exam':
            key = (event['code'], event['week'], event['kind'])
            ordinals[key] += 1
            ordinal = ordinals[key]
            online = event['kind'] == 'lecture' and _ONLINE.get(event['title']) == ordinal
            event['attendance'] = 'online' if online else 'offline'
            event['school_attendance'] = event['attendance']
            event['reminder_paused'] = event['code'] in paused
            event['cancelled'] = event['cancelled'] or event['code'] in excluded
            if not online and not event['reminder_paused']:
                event['minutes'] = 20
        event['minutes'] = override.get('minutes', event['minutes'])
        event.pop('reminder_rules', None)
        if 'reminder_rules' in override:
            event['reminder_rules'] = override['reminder_rules']
        legacy_at = (datetime.fromisoformat(start_value).timestamp() - event['minutes'] * 60
                     if start_value and event['minutes'] is not None else None)
        for at, content in rule_occurrences(event, legacy_at).items():
            if at > now - 120:
                personal_reminders[f'{event_id}:rule:{at}'] = (at, content)
        if event['cancelled'] or event['minutes'] is None or not start_value:
            continue
        start = datetime.fromisoformat(start_value)
        at = start.timestamp() - event['minutes'] * 60
        if at <= now - 120:
            continue
        if _has_manual_reminder(active, event, start, at):
            covered += 1
            continue
        if override or event['kind'] == 'exam':
            content = f"个人日程「{event['title']}」{start:%m-%d %H:%M} 开始（北京时间）"
        else:
            content = f"线下课「{event['title']}」{start:%m-%d %H:%M} 开课（北京时间）"
        if event['location']:
            content += f"，地点 {event['location']}"
        if event['kind'] == 'exam':
            reminder_key = f'{event_id}:{at}'
        else:
            reminder_key = f"{term}:{event['code']}:{event['week']}:{event['kind']}:{ordinal}:{at}"
        if 'starts_at' in override or 'minutes' in override:
            personal_reminders[f'{event_id}:{at}'] = (at, content + '。')
        else:
            reminders[reminder_key] = (at, content + '。')
    state['reminders'] = sorted(reminders.keys() | personal_reminders.keys())
    changed = any(prior.get(field) != state[field] for field in ('events', 'term', 'reminders'))
    await scheduler.replace_source(channel, LEGACY_ORIGIN, {}, 0, now=now)
    await scheduler.replace_source(channel, ORIGIN, reminders, state['updated_at'] + FRESH_SECONDS, now=now)
    personal_until = max((at for at, _ in personal_reminders.values()), default=now) + 120
    await scheduler.replace_source(channel, PERSONAL_ORIGIN, personal_reminders, personal_until, now=now)
    await scheduler.db.kv_set(_key(channel), json.dumps(state, ensure_ascii=False))
    pending = await scheduler.db.query_one(
        "SELECT COUNT(*) AS count FROM scheduled_tasks WHERE channel_key=? AND origin IN (?,?) AND status='active'",
        (channel, ORIGIN, PERSONAL_ORIGIN),
    )
    return {'changed': changed, 'events': len(rows), 'reminders': pending['count'], 'covered_by_manual': covered}


async def set_course_paused(scheduler, channel: str, query: str, paused: bool,
                            *, exclude: bool = False) -> str:
    async with scheduler.db.transaction():
        prior = await read(scheduler.db, channel)
        if not prior['updated_at']:
            raise ValueError('请先同步燕大日程。')
        courses = [{'code': row['code'], 'name': row['title']} for row in prior['events'] if row['kind'] != 'exam']
        code, name = match_course(query, courses)
        state = {**prior, 'events': [dict(event) for event in prior['events']]}
        by_term = state['paused_courses'] = dict(prior.get('paused_courses', {}))
        codes = set(by_term.get(state['term'], []))
        if paused:
            codes.add(code)
        else:
            codes.discard(code)
        by_term[state['term']] = sorted(codes)
        if exclude or not paused:
            exclusions = state['excluded_courses'] = dict(prior.get('excluded_courses', {}))
            excluded = set(exclusions.get(state['term'], []))
            if exclude:
                excluded.add(code)
            else:
                excluded.discard(code)
            exclusions[state['term']] = sorted(excluded)
        await _project(scheduler, channel, state, prior, time.time())
        return name


async def set_occurrence_override(scheduler, channel: str, event_id: str, changes: dict | None,
                                  *, expected: dict | None = None) -> dict:
    async with scheduler.db.transaction():
        prior = await read(scheduler.db, channel)
        event = next((item for item in prior['events'] if item.get('id') == event_id), None)
        if event is None or (expected is not None and event != expected):
            raise ValueError('该场次已变化，请重新查询个人日程。')
        state = {**prior, 'events': [dict(item) for item in prior['events']]}
        overrides = state['occurrence_overrides'] = dict(prior.get('occurrence_overrides', {}))
        if changes is None:
            retained = overrides.pop(event_id, {}).get('reminder_rules')
            if retained and not event.get('school_removed'):
                overrides[event_id] = {'reminder_rules': retained}
            if event.get('school_removed'):
                state['events'] = [item for item in state['events'] if item['id'] != event_id]
        else:
            overrides[event_id] = {**overrides.get(event_id, {}), **changes}
        await _project(scheduler, channel, state, prior, time.time())
        return next((item for item in state['events'] if item['id'] == event_id), {**event, 'cancelled': True})


async def mark_failed(db, channel: str) -> None:
    async with db.transaction():
        state = await read(db, channel)
        state['status'] = 'failed'
        await db.kv_set(_key(channel), json.dumps(state, ensure_ascii=False))
