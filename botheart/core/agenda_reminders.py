"""Calendar-relative reminders, shared by personal and campus agenda events."""
from datetime import datetime, time, timedelta
import re

from botheart.core.clock import from_ts


RULES_SCHEMA = {
    'type': 'array', 'maxItems': 8, 'items': {
        'type': 'object', 'additionalProperties': False,
        'properties': {
            'from_days_before': {'type': 'integer', 'minimum': 0, 'maximum': 30},
            'to_days_before': {'type': 'integer', 'minimum': 0, 'maximum': 30},
            'clock': {'type': 'string', 'description': '北京时间 HH:MM；0 天表示事项当天'},
        }, 'required': ['from_days_before', 'to_days_before', 'clock'],
    },
}


def normalize_rules(rules: list) -> list[dict]:
    if not isinstance(rules, list) or len(rules) > 8:
        raise ValueError('每项日程最多设置 8 条提醒规则。')
    normalized = []
    slots = set()
    for rule in rules:
        if not isinstance(rule, dict) or rule.keys() != {'from_days_before', 'to_days_before', 'clock'}:
            raise ValueError('提醒规则须提供起止提前天数和时间。')
        first, last, clock = rule['from_days_before'], rule['to_days_before'], rule['clock']
        if (type(first) is not int or type(last) is not int or not 0 <= last <= first <= 30
                or not isinstance(clock, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', clock)):
            raise ValueError('提前天数须在 0 至 30 天之间，起始天数不能小于结束天数，时间格式为 HH:MM。')
        for day in range(last, first + 1):
            if (day, clock) in slots:
                raise ValueError('提醒规则的日期和时间重叠。')
            slots.add((day, clock))
        normalized.append(dict(rule))
    return normalized


def rule_occurrences(event: dict, legacy_at: float | None = None) -> dict[float, str]:
    if not event.get('starts_at') or event.get('cancelled') or event.get('completed_at'):
        return {}
    start = from_ts(datetime.fromisoformat(event['starts_at']).timestamp())
    result = {}
    for rule in event.get('reminder_rules', ()):
        clock = time.fromisoformat(rule['clock'])
        for days in range(rule['from_days_before'], rule['to_days_before'] - 1, -1):
            at = datetime.combine(start.date() - timedelta(days=days), clock, tzinfo=start.tzinfo).timestamp()
            if at >= start.timestamp() or at == legacy_at:
                continue
            label = f'还有 {days} 天' if days else '今天'
            location = f"，地点 {event['location']}" if event.get('location') else ''
            result[at] = f"日程「{event['title']}」{label}，{start:%m-%d %H:%M}{location}。"
    return result


def validate_rule_times(event: dict) -> None:
    if not event.get('reminder_rules'):
        return
    if not event.get('starts_at'):
        raise ValueError('请先为日程设置具体时间。')
    start = from_ts(datetime.fromisoformat(event['starts_at']).timestamp())
    if any(rule['to_days_before'] == 0 and time.fromisoformat(rule['clock']) >= start.time()
           for rule in event['reminder_rules']):
        raise ValueError('当天提醒须早于日程时间。')
