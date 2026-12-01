import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from botheart.core.db import DB
from botheart.core.scheduler import SchedulerService
from botheart.ysu.agenda import refresh, read
from botheart.ysu.queries import _academic
from botheart.ysu.relay import create_app
from botheart.ysu import timetable
from botheart.ysu.timetable import CAMPUS_TZ


async def test_campus_refresh_preserves_last_snapshot_and_deduplicates_manual_reminders(tmp_path):
    db = DB(tmp_path / 'campus.db')
    await db.init()
    scheduler = SchedulerService(db, None)
    channel = 'qqbot:private:owner'
    first = (datetime.now(CAMPUS_TZ) + timedelta(days=8)).replace(hour=8, minute=0, second=0, microsecond=0)
    second = first + timedelta(days=1)
    third = second + timedelta(hours=2)
    meetings = [dict(code='prob', title='概率论与数理统计B', starts_at=dt.isoformat(), week=14,
                     kind='lecture', location='C204') for dt in (first, second, third)]
    meetings.append(dict(title='程序设计考试', date=None, starts_at=None, kind='exam', location=''))
    snapshot = dict(version=1, term='2026-2027-1', events=meetings)
    try:
        manual = await scheduler.add_once(channel, second.timestamp() - 1200,
                                          '概率论与数理统计B 08:00 上课，线下', 'owner')
        first_report = await refresh(scheduler, channel, json.dumps(snapshot))
        assert first_report['changed'] and first_report['covered_by_manual'] == 1
        assert not (await refresh(scheduler, channel, json.dumps(snapshot)))['changed']
        rows = await scheduler.list_active(channel)
        assert {r['run_at'] for r in rows} == {second.timestamp() - 1200, third.timestamp() - 1200}
        assert any(r['id'] == manual for r in rows)
        assert [e['attendance'] for e in (await read(db, channel))['events'][:3]] == ['online', 'offline', 'offline']
        assert (await read(db, channel))['events'][3]['starts_at'] is None
        with pytest.raises(ValueError):
            await refresh(scheduler, channel, '临时不可用')
        assert (await read(db, channel))['status'] == 'failed'
        assert len((await read(db, channel))['events']) == 4
        meetings[2]['starts_at'] = (third + timedelta(hours=1)).isoformat()
        await db.execute("UPDATE scheduled_tasks SET status='done' WHERE origin='ysu-agenda'")
        await refresh(scheduler, channel, json.dumps(snapshot))
        assert {r['run_at'] for r in await scheduler.list_active(channel)} == {
            second.timestamp() - 1200, third.timestamp() + 2400,
        }
    finally:
        await db.close()


async def test_campus_agenda_relay_returns_full_remaining_term(monkeypatch):
    today = date(2026, 11, 30)
    monkeypatch.setattr(timetable, 'today', lambda: today)
    calls = []
    lecture = SimpleNamespace(weeks_bitmap='111', weeks='', week_day=1, start_section=1, end_section=1,
                              code='prob', name='概率论', classroom='C204')
    lab = SimpleNamespace(weeks_bitmap='010', weeks='', week_day=2, start_section=1, end_section=1,
                          code='lab', name='算法实验', classroom='C206')
    exam = SimpleNamespace(name='高数', exam_date='2026-12-16', exam_time='', exam_start_time='9:00',
                           exam_location='C305')

    class School:
        def query_term_calendar(self, *, term):
            return SimpleNamespace(term='2026-2027-1', start_date=today.isoformat(), total_weeks=3)

        def query_class_periods(self):
            return [SimpleNamespace(is_in_use=True, section=1, start_time='8:00', end_time='8:45')]

        def query_schedule(self, *, term):
            calls.append('lecture')
            return [lecture]

        def query_schedule_experimental(self, *, term, course_category):
            calls.append(course_category)
            return [lab]

        def query_exams(self, *, term):
            calls.append('exam')
            return [exam]

    async def execute(query):
        return _academic(School(), query)

    token = 'campus_agenda_fixture_token_for_relay'
    async with TestClient(TestServer(create_app(token, execute))) as client:
        async with client.post('/query', data='agenda-snapshot') as response:
            assert response.status == 401
        async with client.post('/query', data='agenda-snapshot', headers={'Authorization': f'Bearer {token}'}) as response:
            assert response.status == 200
            snapshot = await response.json(content_type=None)
            events = snapshot['events']
            assert snapshot['periods'] == [{'number': 1, 'start': '08:00', 'end': '08:45'}]
            assert (events[0]['start_section'], events[0]['end_section']) == (1, 1)
            assert events[0]['ends_at'] == '2026-11-30T08:45:00+08:00'
    assert calls == ['lecture', 'experiment', 'exam']
    assert [(event['kind'], event['starts_at'][:10]) for event in events] == [
        ('lecture', '2026-11-30'), ('lecture', '2026-12-07'), ('lab', '2026-12-08'),
        ('lecture', '2026-12-14'), ('exam', '2026-12-16'),
    ]


async def test_owner_course_reminder_pause_survives_sync(tmp_path, monkeypatch):
    from botheart.plugins.builtin.ysu import change_agenda_reminders, sync_agenda_message
    from botheart.config import settings
    from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform

    db = DB(tmp_path / 'campus.db')
    await db.init()
    scheduler = SchedulerService(db, None)
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    key = channel.key()
    monkeypatch.setattr(settings, 'ysu_owner_channel', key)
    starts = (datetime.now(CAMPUS_TZ) + timedelta(days=5)).replace(microsecond=0)
    events = [dict(code='pe', title='体育Ⅲ', starts_at=starts.isoformat(), week=14, kind='lecture', location='')]
    raw = json.dumps(dict(version=1, term='2026-2027-1', events=events))

    async def owner(message):
        return message.sender_id == 'owner'

    try:
        await refresh(scheduler, key, raw)
        assert len(await scheduler.list_active(key)) == 1
        msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner',
                          sender_name='本人', raw_text='体育不上了已经')
        denied = msg.model_copy(update={'sender_id': 'someone-else'})
        ctx = SimpleNamespace(msg=denied, scheduler=scheduler, db=db, is_owner=owner, send_permission=None)
        assert await change_agenda_reminders(ctx, denied) is None
        assert len(await scheduler.list_active(key)) == 1
        ctx.msg = msg
        assert '个人日程跳过' in await change_agenda_reminders(ctx, msg)
        assert await scheduler.list_active(key) == []

        async def query(_query, args):
            assert args == 'agenda-snapshot'
            return raw

        monkeypatch.setattr('botheart.plugins.builtin.ysu._query_result', query)
        msg.raw_text = '严格按照课表建'
        assert '0 条待发' in await sync_agenda_message(ctx, msg)
        assert (await read(db, key))['events'][0]['reminder_paused'] is True
        assert (await read(db, key))['events'][0]['cancelled'] is True
        msg.raw_text = '恢复燕大课程提醒 体育'
        assert '恢复' in await change_agenda_reminders(ctx, msg)
        assert len(await scheduler.list_active(key)) == 1
    finally:
        await db.close()


async def test_personal_changes_leave_school_snapshot_intact(tmp_path, monkeypatch):
    from botheart.config import settings
    from botheart.plugins.builtin.agenda import agenda
    from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform

    db = DB(tmp_path / 'campus.db')
    await db.init()
    try:
        scheduler = SchedulerService(db, None)
        channel = 'qqbot:private:owner'
        monkeypatch.setattr(settings, 'ysu_owner_channel', channel)
        chat = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')

        async def owner(message):
            return message.sender_id == 'owner'

        msg = ChatMessage(platform=chat.platform, channel=chat, sender_id='owner', sender_name='本人')
        ctx = SimpleNamespace(msg=msg, scheduler=scheduler, db=db, is_owner=owner)
        start = (datetime.now(CAMPUS_TZ) + timedelta(days=5)).replace(second=0, microsecond=0)
        event = dict(code='pe', title='体育Ⅲ', starts_at=start.isoformat(), week=14, kind='lecture', location='')
        raw = json.dumps(dict(version=1, term='2026-2027-1', events=[event]))
        await refresh(scheduler, channel, raw)
        first = (await read(db, channel))['events'][0]
        moved = start + timedelta(hours=2)
        msg.raw_text = '体育课也许改到别的时间'
        assert 'error' in await agenda(ctx, 'update', event_id=first['id'], starts_at=moved.isoformat(), minutes=10)
        msg.raw_text = f'把 {first["id"]} 改到 {moved:%Y-%m-%d %H:%M}，提前 10 分钟提醒'
        assert (await agenda(ctx, 'update', event_id=first['id'], starts_at=moved.isoformat(), minutes=10))['changed']
        await refresh(scheduler, channel, raw)
        updated = (await read(db, channel))['events'][0]
        assert updated['school_starts_at'] == start.isoformat()
        assert updated['starts_at'] == moved.isoformat()
        reminder, = await scheduler.list_active(channel)
        assert reminder['run_at'] == moved.timestamp() - 600
        assert reminder['origin'] == 'ysu-personal-agenda'
        with pytest.raises(ValueError):
            await refresh(scheduler, channel, '教务临时不可用')
        assert (await read(db, channel))['status'] == 'failed'
        assert (await scheduler.list_active(channel))[0]['valid_until'] > reminder['run_at']
        await refresh(scheduler, channel, json.dumps(dict(version=1, term='2026-2027-1', events=[])))
        detached = (await read(db, channel))['events'][0]
        assert detached['school_removed'] and detached['starts_at'] == moved.isoformat()
        assert len(await scheduler.list_active(channel)) == 1
        await refresh(scheduler, channel, raw)
        msg.raw_text = f'跳过 {first["id"]}'
        assert (await agenda(ctx, 'cancel', event_id=first['id']))['changed']
        await refresh(scheduler, channel, raw)
        assert (await read(db, channel))['events'][0]['cancelled'] is True
        assert not await scheduler.list_active(channel)
        result = await agenda(ctx, 'list', starts_at=start.isoformat())
        assert result['events'] == [] and len(result['skipped_campus_events']) == 1
        msg.raw_text = f'恢复 {first["id"]}'
        assert (await agenda(ctx, 'restore', event_id=first['id']))['changed']
        restored = (await read(db, channel))['events'][0]
        assert restored['starts_at'] == start.isoformat() and not restored.get('cancelled')
    finally:
        await db.close()
