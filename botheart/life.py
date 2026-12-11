"""Owner-scoped busy snapshots and deterministic life planning."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from botheart.config import settings
from botheart.core.clock import local_tz
from botheart.plugins.builtin.agenda import read_personal_agenda
from botheart.ysu.agenda import read as read_campus

ZONE = local_tz()
WINDOW = 7 * 86400


def merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def free_slots(first, last, duration, occupied, limit=2):
    cursor = first
    result = []
    for start, end in merge_intervals([*occupied, (last, last)]):
        if start >= last:
            start = last
        while start >= cursor + duration and len(result) < limit:
            result.append((cursor, cursor + duration))
            cursor += duration
        if len(result) == limit:
            break
        cursor = max(cursor, end)
        if cursor >= last:
            break
    return result


def busy_key(channel):
    return f'life:busy:{channel}'


async def store_busy(db, channel, token_hash, intervals, now):
    if any(start >= end or start < now - 300 or end > now + WINDOW + 300 for start, end in intervals):
        raise ValueError('忙闲时段须在接下来 7 天内。')
    merged = merge_intervals((max(start, now), min(end, now + WINDOW))
                             for start, end in intervals if end > now and start < now + WINDOW)
    last = max((end for _, end in merged), default=now) if len(intervals) == 200 else now + WINDOW
    await db.kv_set(busy_key(channel), json.dumps({'at': now, 'until': last, 'device': token_hash, 'intervals': merged}))
    return len(merged)


async def read_busy(db, channel, now):
    raw = await db.kv_get(busy_key(channel))
    if not raw:
        return None
    snapshot = json.loads(raw)
    if now >= snapshot['at'] + WINDOW or not await db.query_one(
            'SELECT 1 FROM companion_devices WHERE token_hash=? AND last_seen_at>?',
            (snapshot['device'], now - settings.companion_device_idle_days * 86400)):
        await db.execute('DELETE FROM kv WHERE key=? AND value=?', (busy_key(channel), raw))
        return None
    return snapshot


async def active_events(db, channel):
    personal = (await read_personal_agenda(db, channel))['events'].values()
    campus = await read_campus(db, channel) if channel == settings.ysu_owner_channel else None
    events = [row for row in [*personal, *(campus['events'] if campus else ())]
              if (row.get('starts_at') or row.get('deadline')) and not row.get('cancelled') and not row.get('completed_at')]
    events.sort(key=lambda row: timestamp(row['starts_at']) if row.get('starts_at') else float('inf'))
    return events, campus


def timestamp(value):
    return int(datetime.fromisoformat(value).timestamp())


def occupied_intervals(events):
    for row in events:
        if row.get('deadline'):
            continue
        start = timestamp(row['starts_at'])
        if row.get('ends_at'):
            end = timestamp(row['ends_at'])
            if row.get('school_starts_at'):
                end += start - timestamp(row['school_starts_at'])
        else:
            end = start + 60
        if end > start:
            yield start, end


def local_text(ts):
    return datetime.fromtimestamp(ts, ZONE).strftime('%m月%d日 %H:%M')


def brief_text(events, campus, day, now):
    first = int(datetime.combine(day, datetime.min.time(), ZONE).timestamp())
    last = first + 86400
    lines = []
    for event in events:
        if not event.get('starts_at'):
            continue
        at = timestamp(event['starts_at'])
        if first <= at < last:
            stamp = datetime.fromtimestamp(at, ZONE).strftime('%H:%M')
            label = '截止 ' if event.get('deadline') else ''
            place = '线上' if event.get('attendance') == 'online' else event.get('location', '')
            lines.append(f"{stamp} {label}{event['title']}" + (f' · {place}' if place and place != '—' else ''))
    overdue = sum(1 for event in events if event.get('deadline') and event.get('starts_at')
                  and timestamp(event['starts_at']) < min(first, now))
    if overdue:
        lines.append(f'还有 {overdue} 项已到截止时间的待办。')
    if campus and campus['status'] != 'current':
        lines.append('教务日程尚未确认是最新版本。')
    if not lines:
        return ''
    return f'{day:%m月%d日}安排（北京时间）\n' + '\n'.join(lines[:16]) + ('\n其余安排请查看日历。' if len(lines) > 16 else '')
