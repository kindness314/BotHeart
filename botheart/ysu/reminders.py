"""Owner-scoped course reminders projected from a fresh timetable snapshot."""
from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from datetime import datetime

from botheart.ysu.timetable import CAMPUS_TZ

ORIGIN = 'ysu'
REFRESH_SECONDS = 7200
FRESH_SECONDS = 3 * REFRESH_SECONDS


def state_key(channel: str) -> str:
    return f'ysu:course-reminders:{channel}'


def decode_snapshot(raw: str) -> dict:
    result = json.loads(raw)
    if not isinstance(result, dict) or not re.fullmatch(r'\d{4}-\d{4}-[12]', str(result.get('term', ''))):
        raise ValueError('invalid term')
    meetings = result.get('meetings')
    if not isinstance(meetings, list) or len(meetings) > 500:
        raise ValueError('invalid meeting list')
    for meeting in meetings:
        if (not isinstance(meeting, dict) or not all(isinstance(meeting.get(k), str) and meeting[k] for k in ('code', 'name', 'starts'))
                or type(meeting.get('week')) is not int or not 1 <= meeting['week'] <= 60):
            raise ValueError('invalid meeting')
        starts = datetime.fromisoformat(meeting['starts'])
        if starts.utcoffset() is None or starts.utcoffset() != starts.astimezone(CAMPUS_TZ).utcoffset():
            raise ValueError('invalid campus time')
    return result


def planned_events(term: str, meetings: list[dict], rules: dict) -> dict[str, tuple[float, str]]:
    by_course_week = defaultdict(dict)
    for item in meetings:
        starts = datetime.fromisoformat(item['starts'])
        by_course_week[item['code'], item['week']][starts] = item['name']
    events = {}
    for rule in rules.values():
        if rule.get('term', term) != term:
            continue
        code, ordinal, minutes = rule['code'], rule['ordinal'], rule['minutes']
        for (course, week), meetings_in_week in by_course_week.items():
            if course != code or len(meetings_in_week) < ordinal:
                continue
            starts, name = sorted(meetings_in_week.items())[ordinal - 1]
            when = starts.astimezone(CAMPUS_TZ).strftime('%m-%d %H:%M')
            events[f'{term}:{code}:{week}:{ordinal}'] = (
                starts.timestamp() - minutes * 60, f'线上课「{name}」{when} 开课（北京时间）。',
            )
    return events


def match_course(course: str, entries: list[dict]) -> tuple[str, str]:
    query = re.sub(r'\s+', '', course).casefold()
    if query == '大物':
        query = '大学物理'
    by_code = {row['code']: row['name'] for row in entries}
    if course in by_code:
        return course, by_code[course]
    exact = [(code, name) for code, name in by_code.items() if re.sub(r'\s+', '', name).casefold() == query]
    matches = exact or [(code, name) for code, name in by_code.items() if query in re.sub(r'\s+', '', name).casefold()]
    if not query or not matches:
        raise ValueError('本周和下周未找到这门课，请使用教务课名或课程代码。')
    if len(matches) != 1:
        raise ValueError('匹配到多门课程，请用课程代码：' + '、'.join(f'{name}（{code}）' for code, name in matches[:6]))
    return matches[0]


async def read_state(db, channel: str) -> dict:
    raw = await db.kv_get(state_key(channel))
    return json.loads(raw) if raw else {'rules': {}, 'term': '', 'refreshed_at': 0}


async def apply_snapshot(scheduler, channel: str, state: dict, snapshot: dict) -> None:
    now = time.time()
    state.update(term=snapshot['term'], refreshed_at=now)
    events = planned_events(snapshot['term'], snapshot['meetings'], state['rules'])
    state['events'] = events
    async with scheduler.db.transaction():
        await scheduler.replace_source(channel, ORIGIN, events, now + FRESH_SECONDS, now=now)
        await scheduler.db.kv_set(state_key(channel), json.dumps(state, ensure_ascii=False))


async def describe(scheduler, channel: str, state: dict) -> str:
    rules = state['rules']
    if not rules:
        return '当前没有燕大线上课提醒。'
    lines = ['燕大线上课提醒（按教学周内同一课程的开课顺序）：']
    for rule in rules.values():
        lines.append(f"- {rule['name']}（{rule['code']}），每周第 {rule['ordinal']} 次，提前 {rule['minutes']} 分钟")
    if time.time() - state['refreshed_at'] > FRESH_SECONDS:
        lines.append('课表快照已过期，暂不发送旧安排。')
    else:
        rows = [row for row in await scheduler.list_active(channel) if row['origin'] == ORIGIN and row['run_at'] > time.time()]
        if rows:
            for row in sorted(rows, key=lambda item: item['run_at'])[:4]:
                when = datetime.fromtimestamp(row['run_at'], CAMPUS_TZ).strftime('%m-%d %H:%M')
                lines.append(f"- {when} 提醒：{row['content']}")
        else:
            lines.append('当前课表快照中没有匹配的后续提醒。')
    return '\n'.join(lines)
