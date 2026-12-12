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


def early_class_warning(events, day, *, cutoff_minutes: int = 8 * 60 + 30) -> dict | None:
    """Detect whether `day` has an early-morning class/event (06:00 ~ cutoff_minutes, default 08:30)."""
    first = int(datetime.combine(day, datetime.min.time(), ZONE).timestamp())
    last = first + 86400
    earliest: tuple[int, dict] | None = None
    for event in events:
        if event.get('deadline') or not event.get('starts_at'):
            continue
        at = timestamp(event['starts_at'])
        if not (first <= at < last):
            continue
        local = datetime.fromtimestamp(at, ZONE)
        minutes_of_day = local.hour * 60 + local.minute
        if 6 * 60 <= minutes_of_day <= cutoff_minutes:
            if earliest is None or at < earliest[0]:
                place = '线上' if event.get('attendance') == 'online' else (event.get('location') or '')
                earliest = (at, {
                    'time': local.strftime('%H:%M'),
                    'title': str(event.get('title') or '').strip(),
                    'location': '' if place == '—' else str(place).strip(),
                })
    return earliest[1] if earliest is not None else None


async def _read_open_tasks_summary(db, limit: int = 5) -> list[dict]:
    try:
        rows = await db.query(
            "SELECT id,title,status,priority,due_at FROM tasks "
            "WHERE status IN ('todo','claimed','in_progress','blocked') "
            "ORDER BY CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END, "
            "CASE WHEN COALESCE(due_at,0)<=0 THEN 1 ELSE 0 END, due_at ASC, updated_at DESC LIMIT ?",
            (limit,),
        )
        return list(rows)
    except Exception:
        return []


async def _read_automation_status_lines(db, today_iso: str) -> list[str]:
    lines: list[str] = []
    if settings.douyin_recovery_owner_channel and settings.douyin_recovery_socket:
        watch_state = (await db.kv_get('douyin:watch:last_state') or '').strip()
        streak_date = (await db.kv_get('douyin:streak:notified_date') or '').strip()
        if watch_state in ('login_required', 'account_mismatch'):
            lines.append('抖音：⚠️ 登录异常，请检查恢复')
        elif streak_date == today_iso:
            lines.append('抖音：🔥 今日火花已续')
        elif settings.douyin_streak_enabled:
            lines.append(f"抖音：⏳ 今日火花待续（计划 {settings.douyin_streak_time or '09:00'}）")
    if settings.anyrouter_owner_channel and settings.anyrouter_relay_socket:
        ar_date = (await db.kv_get('anyrouter:notified_date') or '').strip()
        ar_prob = (await db.kv_get('anyrouter:notified_problem') or '').strip()
        if ar_date == today_iso:
            lines.append('AnyRouter：✅ 今日已签到')
        elif ar_prob.startswith(f'{today_iso}:'):
            lines.append(f"AnyRouter：⚠️ 今日签到异常（{ar_prob.split(':', 1)[1]}）")
        else:
            lines.append(f"AnyRouter：⏳ 待签到（计划 {settings.anyrouter_checkin_time or '08:30'}）")
    return lines


async def build_rich_brief(db, channel: str, day, now: int, *, mode: str = 'morning') -> str:
    """Build a unified one-screen brief fusing YSU classes, personal agenda, task board, and automation status."""
    events, campus = await active_events(db, channel)
    base = brief_text(events, campus, day, now)
    early = early_class_warning(events, day) if mode == 'evening' else None
    tasks = await _read_open_tasks_summary(db, limit=5)
    today_iso = datetime.fromtimestamp(now, ZONE).date().isoformat()
    auto_lines = await _read_automation_status_lines(db, today_iso)

    if not base and not early and not tasks and not auto_lines:
        return ''

    sections: list[str] = []
    if early is not None:
        loc = f" · {early['location']}" if early['location'] else ''
        today_date = datetime.fromtimestamp(now, ZONE).date()
        delta_days = (day - today_date).days
        if delta_days == 1:
            sections.append(f"⏰ 早八预警：明天 {early['time']} 有「{early['title']}」{loc}，今晚记得早点休息。")
        elif delta_days == 2:
            sections.append(f"⏰ 早八提醒：后天 {early['time']} 有「{early['title']}」{loc}。")
        else:
            sections.append(f"⏰ 早八提醒：{day:%m月%d日} {early['time']} 有「{early['title']}」{loc}。")

    if base:
        sections.append(base)
    else:
        sections.append(f'{day:%m月%d日}安排（北京时间）\n暂无课程或定时日程。')

    if tasks:
        status_map = {'todo': '待办', 'claimed': '已认领', 'in_progress': '进行中', 'blocked': '阻塞'}
        prio_map = {'urgent': '紧急', 'high': '高', 'normal': '', 'low': ''}
        task_lines = []
        for t in tasks:
            st = status_map.get(str(t.get('status') or ''), str(t.get('status') or ''))
            pr = prio_map.get(str(t.get('priority') or ''), '')
            tag = f"{st}/{pr}" if pr else st
            due_val = float(t.get('due_at') or 0)
            due = f"（截止 {datetime.fromtimestamp(due_val, ZONE):%m-%d}）" if due_val > 0 else ''
            task_lines.append(f"· [{tag}] {t['id']} {t['title']}{due}")
        sections.append('【任务板待办】\n' + '\n'.join(task_lines))

    if auto_lines:
        sections.append('【自动化状态】\n' + '\n'.join(f'· {item}' for item in auto_lines))

    return '\n\n'.join(sections)
