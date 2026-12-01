from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from botheart.core.db import DB
from botheart.core.scheduler import SchedulerService
from botheart.ysu.timetable import CAMPUS_TZ
from botheart.plugins.builtin.agenda import agenda
from botheart.plugins.builtin.reminder import _history, _list, _manage
from botheart.schemas.message import ChatChannel, ChatMessage, ChannelType, Platform



@pytest.mark.parametrize('utterance', [
    '明天可能去图书馆', '帮我记下明天去图书馆', '安排是明天 14:00 去图书馆，提前 20 分钟提醒',
])
async def test_inferred_agenda_never_authorizes_a_reminder(tmp_path, utterance):
    async with _agenda_context(tmp_path) as (ctx, say, start):
        say(utterance)
        result = await agenda(ctx, 'add', title='去图书馆', starts_at=start.isoformat(), minutes=20)
        assert 'confirmation' in result
        assert (await agenda(ctx, 'list'))['events'] == []



@asynccontextmanager
async def _agenda_context(tmp_path):
    db = DB(tmp_path / 'explicit-agenda.db')
    await db.init()
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')

    async def is_owner(msg):
        return msg.sender_id == channel.channel_id

    ctx = SimpleNamespace(db=db, scheduler=SchedulerService(db, None), is_owner=is_owner)

    def say(text):
        ctx.msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner', sender_name='本人', raw_text=text)

    try:
        yield ctx, say, datetime.now(CAMPUS_TZ).replace(hour=14, minute=0, second=0, microsecond=0) + timedelta(days=1)
    finally:
        await db.close()

async def test_agenda_confirmation_is_explicit_and_rescheduling_replaces_reminder(tmp_path):
    db = DB(tmp_path / 'agenda.db')
    await db.init()
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    async def is_owner(msg):
        return msg.sender_id == 'owner'
    ctx = SimpleNamespace(db=db, scheduler=SchedulerService(db, None), is_owner=is_owner, person_id_of=None)
    start = datetime.now(CAMPUS_TZ).replace(hour=14, minute=0, second=0, microsecond=0) + timedelta(days=1)

    def say(text, sender='owner'):
        ctx.msg = ChatMessage(platform=channel.platform, channel=channel, sender_id=sender, sender_name=sender, raw_text=text)

    try:
        say('明天可能去图书馆')
        result = await agenda(ctx, 'add', title='去图书馆', starts_at=start.isoformat(), minutes=20)
        code = result['confirmation']
        assert (await agenda(ctx, 'list'))['events'] == []
        assert await ctx.scheduler.list_active(channel.key()) == []
        assert 'error' in await agenda(ctx, 'confirm', event_id=code)
        say('确认日程 ' + code, 'someone-else')
        assert 'error' in await agenda(ctx, 'confirm', event_id=code)
        say('确认日程 ' + code)
        event = (await agenda(ctx, 'confirm', event_id=code))['event']
        assert (await agenda(ctx, 'confirm', event_id=code))['event'] == event
        assert len(await ctx.scheduler.list_active(channel.key())) == 1
        say('把去图书馆改到后天下午两点')
        later = start + timedelta(days=1)
        await agenda(ctx, 'update', event_id=event['id'], starts_at=later.isoformat())
        reminders = await ctx.scheduler.list_active(channel.key())
        assert [r['run_at'] for r in reminders] == [later.timestamp() - 1200]
        say('取消去图书馆')
        await agenda(ctx, 'cancel', event_id=event['id'])
        assert not await ctx.scheduler.list_active(channel.key())
        assert (await agenda(ctx, 'list'))['events'] == []
        say('帮我记下明天 14:00 交报告，提前十分钟提醒')
        event = (await agenda(ctx, 'add', title='交报告', starts_at=start.isoformat(), minutes=10))['event']
        assert event['title'] == '交报告'
        reminder, = await ctx.scheduler.list_active(channel.key())
        assert '请通过原日程修改提醒' in await _manage(ctx, reminder['id'], 'skip_next')
        day = datetime.fromtimestamp(reminder['run_at']).date().isoformat()
        await db.execute(
            'INSERT INTO reminder_deliveries(reminder_id,channel_key,scheduled_at,recorded_at,content,state)'
            " VALUES(?,?,?,?,?,'sent')",
            (reminder['id'], channel.key(), reminder['run_at'], reminder['run_at'], reminder['content']),
        )

        async def allowed(key):
            return key == channel.key() and ctx.msg.sender_id == 'owner'

        ctx.scheduler.source_permissions[reminder['origin']] = allowed
        assert '交报告' in await _list(ctx)
        assert '交报告' in await _history(ctx, day)
        say('查看提醒', 'former-owner')
        assert '交报告' not in await _list(ctx)
        assert '交报告' not in await _history(ctx, day)
    finally:
        await db.close()
