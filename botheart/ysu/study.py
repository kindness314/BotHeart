"""Resolve direct study requests against the configured owner's exam schedule."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, time as clock
from time import monotonic
from uuid import uuid4

from botheart.config import settings
from botheart.core.db import DB
from botheart.schemas.message import ChannelType, ChatMessage, Platform
from botheart.ysu.queries import Query
from botheart.ysu.relay import query_remote
from botheart.ysu.timetable import CAMPUS_TZ, school_date
from botheart.ysu.worker import run

_INTENT = re.compile(r'(?:我要|我想|帮我|开始)复习(?:\s*(?P<subject>[\w()·+& -]{1,60}))?')
_CHATTER = re.compile(r'^(?:一下|一会|的时候|计划|资料|方法|建议|今天|明天|今晚|现在)'
                      r'|(?:怎么|如何|应该|能不能|但是|然后|因为|不想|不用|再说|可以)|[吗吧呢]$')
_REQUESTED_DAY = re.compile(r'(?:^|\s)(\d{4}-\d{2}-\d{2})$')


@dataclass(frozen=True)
class ExamSlot:
    subject: str
    day: str | None
    start: str | None
    end: str | None

    @property
    def id(self) -> str:
        slot = json.dumps((self.subject, self.day, self.start, self.end), separators=(',', ':'))
        return hashlib.sha256(slot.encode()).hexdigest()

    def _at(self, value: str | None) -> datetime | None:
        if self.day is None or value is None:
            return None
        return datetime.combine(school_date(self.day), clock.fromisoformat(value), CAMPUS_TZ)

    def opens_at(self) -> datetime | None:
        return self._at(self.start)

    def closes_at(self) -> datetime | None:
        return self._at(self.end)


class StudyConflict(ValueError):
    pass


class StudyTasks:
    def __init__(self, db: DB):
        self.db = db

    async def owner_channel(self, person_id: str) -> str | None:
        key = settings.ysu_owner_channel
        platform, _, account = key.partition(':private:')
        if platform not in {'qq', 'qqbot'} or not account:
            return None
        row = await self.db.query_one(
            'SELECT 1 FROM bindings WHERE platform=? AND external_id=? AND person_id=? AND is_owner=1',
            (platform, account, person_id),
        )
        return key if row else None

    async def current(self, person_id: str, owner_channel: str) -> dict | None:
        return await self.db.query_one(
            'SELECT id, subject, ends_at, status, source FROM study_tasks '
            'WHERE person_id=? AND owner_channel=? ORDER BY rowid DESC LIMIT 1',
            (person_id, owner_channel),
        )

    async def by_request(self, person_id: str, owner_channel: str, source: str, request_id: str) -> dict | None:
        return await self.db.query_one(
            'SELECT id, subject, ends_at, status, source FROM study_tasks '
            'WHERE person_id=? AND owner_channel=? AND source=? AND request_id=?',
            (person_id, owner_channel, source, request_id),
        )

    async def create(self, person_id: str, owner_channel: str, source: str, request_id: str,
                     subject: str, ends_at: int, *, exclusive: bool = False,
                     companion_channel_id: str = '', companion_device_id: str = '') -> dict | None:
        async with self.db.transaction():
            if await self.owner_channel(person_id) != owner_channel:
                return None
            # P1-F02：伴侣端直接复习任务在写事务内复验原设备与原 QQ 绑定，阻断查询期间撤销设备后的落库
            if companion_channel_id or companion_device_id:
                from botheart.identity.companion import CompanionDevices

                parts = owner_channel.split(':', 2)
                if len(parts) != 3 or not companion_channel_id or not companion_device_id:
                    return None
                pairing = await CompanionDevices(self.db).authorized_pairing_match(
                    companion_channel_id, parts[0], parts[2], device_id=companion_device_id,
                )
                if pairing is None or pairing.get('person_id') != person_id:
                    return None
            previous = await self.by_request(person_id, owner_channel, source, request_id)
            if previous and not exclusive:
                return previous
            current = await self.current(person_id, owner_channel)
            now = time.time() * 1000
            if exclusive and ends_at <= now:
                raise StudyConflict('这场考试已经开考，请刷新考试列表。')
            if previous and current and current['id'] == previous['id'] and previous['status'] != 'stopped':
                return previous
            if current and current['ends_at'] > now:
                if current['status'] == 'started':
                    raise StudyConflict('手机已确认有复习监测正在进行，请先在 App 中结束它。')
                if exclusive and current['status'] == 'pending':
                    raise StudyConflict('已有待开始的复习任务，请先在 App 中处理它。')
            if ends_at <= now:
                raise StudyConflict('这场考试已经开考，请告诉我要复习哪一门尚未开考的考试。')
            task_id = str(uuid4())
            if previous:
                # Release the canonical key while keeping the historical task and its status.
                await self.db.execute('UPDATE study_tasks SET request_id=? WHERE id=?',
                                      (f'{request_id}#{previous["id"]}', previous['id']))
            await self.db.execute(
                "INSERT INTO study_tasks(id,person_id,owner_channel,source,request_id,subject,ends_at,status) "
                "VALUES(?,?,?,?,?,?,?,'pending')", (task_id, person_id, owner_channel, source, request_id, subject, ends_at),
            )
            return {'id': task_id, 'subject': subject, 'ends_at': ends_at, 'status': 'pending', 'source': source}

    async def acknowledge(self, person_id: str, owner_channel: str, task_id: str, status: str) -> dict | None:
        # Caller holds a write transaction that also covers device authorization.
        task = await self.current(person_id, owner_channel)
        if not task or task['id'] != task_id:
            return None
        if status == 'started' and task['ends_at'] <= time.time() * 1000:
            return None
        if task['status'] == status:
            return task
        if (task['status'], status) not in {('pending', 'started'), ('pending', 'stopped'), ('started', 'stopped')}:
            raise StudyConflict('复习任务状态已变化，请刷新后再试。')
        await self.db.execute('UPDATE study_tasks SET status=? WHERE id=?', (status, task_id))
        return {**task, 'status': status}


def _decode_snapshot(raw: str) -> list[ExamSlot]:
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get('version') != 1 or not isinstance(payload.get('exams'), list):
        raise ValueError('invalid exam snapshot')
    exams = []
    for row in payload['exams']:
        if not isinstance(row, dict) or not isinstance(row.get('subject'), str) or not row['subject'].strip():
            raise ValueError('invalid exam subject')
        day, start, end = row['day'], row['start'], row['end']
        if day is not None:
            school_date(day)
        for value in (start, end):
            if value is not None:
                if not re.fullmatch(r'[0-9]{2}:[0-9]{2}(?::[0-9]{2})?', value):
                    raise ValueError('invalid exam clock')
                clock.fromisoformat(value)
        exams.append(ExamSlot(row['subject'], day, start, end))
    return exams


async def query_exam_slots() -> list[ExamSlot]:
    if settings.ysu_relay_socket or settings.ysu_relay_token:
        raw = await query_remote('exam-snapshot', settings.ysu_relay_socket, settings.ysu_relay_token)
    else:
        raw = await run(Query('exam-snapshot'))
    return _decode_snapshot(raw)


class ExamCache:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._source = None
        self._fetched_at = 0.0
        self._exams: dict[str, ExamSlot] = {}

    async def get(self, owner_channel: str, *, max_age: float) -> dict[str, ExamSlot]:
        async with self._lock:
            source = (owner_channel, settings.ysu_relay_socket, settings.ysu_relay_token)
            if self._source == source and monotonic() - self._fetched_at < max_age:
                return self._exams
            exams = await query_exam_slots()
            if source != (settings.ysu_owner_channel, settings.ysu_relay_socket, settings.ysu_relay_token):
                raise ValueError('exam source changed during lookup')
            self._exams = {exam.id: exam for exam in exams}
            self._source = source
            self._fetched_at = monotonic()
            return self._exams


def _subject_key(subject: str) -> str:
    return ''.join(unicodedata.normalize('NFKC', subject).casefold().split())


def _intent(text: str) -> tuple[str, str | None] | None:
    match = _INTENT.fullmatch(unicodedata.normalize('NFKC', text).strip().rstrip('。!！').rstrip())
    if not match:
        return None
    subject = (match['subject'] or '').strip()
    if _CHATTER.search(subject):
        return None
    day = _REQUESTED_DAY.search(subject)
    if day:
        subject = subject[:day.start()].strip()
    if subject in {'考试', '最近的考试', '下一场考试'}:
        subject = ''
    elif subject.endswith('考试'):
        subject = subject[:-2].strip()
    return _subject_key(subject), day[1] if day else None


def _choose_exam(exams: list[ExamSlot], subject: str, requested_day: str | None,
                 now: datetime) -> tuple[ExamSlot | None, str]:
    if requested_day:
        try:
            school_date(requested_day)
        except ValueError:
            return None, '请用正确的日期重试，例如「我要复习高等数学 2027-01-08」。'
    matches = {}
    for exam in exams:
        if requested_day and exam.day != requested_day:
            continue
        key = _subject_key(exam.subject)
        if subject and subject not in key:
            continue
        opening = exam.opens_at()
        if (exam.day and exam.day < now.date().isoformat()) or (opening and opening <= now):
            continue
        matches[(key, exam.day, exam.start)] = (exam, opening)
    if subject:
        exact = {key: exam for key, exam in matches.items() if key[0] == subject}
        matches = exact or matches
    candidates = list(matches.values())
    if not candidates:
        return None, '本学期没有找到符合条件且尚未开考的考试。请告诉我教务系统里的课程全名或考试日期。'
    if subject and len(candidates) > 1:
        options = '、'.join(dict.fromkeys(f'{exam.subject}（{exam.day or "日期待定"}）' for exam, _ in candidates[:4]))
        return None, f'找到多场可能的考试：{options}。请用「我要复习 课程全名 YYYY-MM-DD」指定一场。'
    scheduled = [(opening, exam) for exam, opening in candidates if opening is not None]
    first = min((opening for opening, _ in scheduled), default=None)
    if first is None or any(opening is None and (not exam.day or exam.day <= first.date().isoformat())
                            for exam, opening in candidates):
        return None, '教务系统还没有明确的考试日期或开考时间。请核对安排，或告诉我另一门开考时间已公布的课程。'
    nearest = [exam for opening, exam in scheduled if opening == first]
    if len(nearest) != 1:
        choices = '、'.join(item.subject for item in nearest[:4])
        return None, f'最近同一时间有多场考试：{choices}。请告诉我具体课程全名。'
    return nearest[0], ''


async def study_reply(db: DB, msg: ChatMessage, person_id: str) -> str | None:
    if db is None or msg is None:
        return None
    channel = msg.channel
    if (msg.is_self or msg.trigger != 'message' or msg.platform != channel.platform
            or channel.channel_type != ChannelType.PRIVATE or msg.sender_id != channel.channel_id
            or channel.platform not in {Platform.COMPANION, Platform.QQ, Platform.QQBOT}):
        return None
    intent = _intent(msg.raw_text)
    if intent is None:
        return None
    tasks = StudyTasks(db)
    owner_channel = await tasks.owner_channel(person_id)
    source = 'app' if channel.platform == Platform.COMPANION else 'qq'
    if owner_channel is None or (source == 'qq' and channel.key() != owner_channel):
        return None
    if source == 'app':
        if not msg.companion_device_id:
            return '当前伴侣设备授权已失效，无法下发复习任务。'
        from botheart.identity.companion import CompanionDevices

        parts = owner_channel.split(':', 2)
        if len(parts) != 3:
            return None
        if await CompanionDevices(db).authorized_pairing_match(
            channel.channel_id, parts[0], parts[2], device_id=msg.companion_device_id,
        ) is None:
            return '当前伴侣设备授权已失效，无法下发复习任务。'
    request_id = f'{channel.key()}:{msg.msg_id or msg.id}'
    task = await tasks.by_request(person_id, owner_channel, source, request_id)
    if task is None:
        try:
            exams = await query_exam_slots()
        except (ValueError, KeyError, TypeError):
            return '暂时无法读取燕大考试安排，请稍后再试。'
        exam, clarification = _choose_exam(exams, *intent, datetime.now(CAMPUS_TZ))
        if exam is None:
            return clarification
        try:
            task = await tasks.create(
                person_id, owner_channel, source, request_id, exam.subject,
                int(exam.opens_at().timestamp() * 1000),
                companion_channel_id=channel.channel_id if source == 'app' else '',
                companion_device_id=msg.companion_device_id if source == 'app' else '',
            )
        except StudyConflict as exc:
            return str(exc)
        if task is None:
            return '拥有者或设备授权已变更，无法下发复习任务。'
    if task['status'] == 'started':
        return f'手机已确认开始「{task["subject"]}」的复习监测。'
    if task['status'] == 'stopped':
        return f'手机已确认结束「{task["subject"]}」的复习监测。'
    opening = datetime.fromtimestamp(task['ends_at'] / 1000, CAMPUS_TZ).strftime('%m月%d日 %H:%M')
    return (f'已在服务器登记「{task["subject"]}」的复习任务，监测截止到 {opening} 开考（北京时间）。'
            '手机尚未开始监测，请打开 BotHeart App 查看任务。')
