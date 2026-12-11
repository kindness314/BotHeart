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


async def test_natural_semantic_create_cancel_sunday_and_companion_channel(tmp_path):
    async with _agenda_context(tmp_path) as (ctx, say, start):
        # 1. Natural phrasing with time before verb + "半小时前"
        say('明天下午2点开会，帮我加个日程提醒，半小时前提醒')
        added = await agenda(ctx, 'add', title='开会', starts_at=start.isoformat(), minutes=30)
        assert added.get('changed') is True
        eid = added['event']['id']

        # 2. Natural cancellation including "取消日程提醒" phrasing & partial title
        say('把明天开会的日程提醒取消掉')
        cancelled = await agenda(ctx, 'cancel', event_id=eid)
        assert cancelled.get('changed') is True
        assert cancelled['event']['cancelled'] is True

        # 3. "周天" must resolve to Sunday (weekday==6), NOT Monday (0)
        from botheart.plugins.builtin.agenda import _time_is_explicit
        from botheart.core.clock import local_tz
        monday_ts = datetime(2026, 12, 7, 10, 0, tzinfo=local_tz()).timestamp()
        sunday_dt = datetime(2026, 12, 13, 10, 0, tzinfo=local_tz())
        monday_next = datetime(2026, 12, 14, 10, 0, tzinfo=local_tz())
        assert _time_is_explicit('这周天上午10点理发', sunday_dt.isoformat(), monday_ts) is True
        assert _time_is_explicit('这周天上午10点理发', monday_next.isoformat(), monday_ts) is False
        assert _time_is_explicit('12月13号上午10点理发', sunday_dt.isoformat(), monday_ts) is True

        # 4. Companion App chat writes to paired QQ channel so App schedule & QQ reminders stay unified
        paired_qq = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
        comp_ch = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id='dev-1')
        ctx.msg = ChatMessage(
            platform=Platform.COMPANION, channel=comp_ch, sender_id='dev-1', sender_name='本人',
            raw_text='帮我建个日程明天下午2点体检，提前15分钟提醒', paired_qq=paired_qq,
        )
        orig_is_owner = ctx.is_owner
        ctx.is_owner = lambda m: orig_is_owner(SimpleNamespace(sender_id='owner'))
        res = await agenda(ctx, 'add', title='体检', starts_at=start.isoformat(), minutes=15)
        assert res.get('changed') is True
        assert len(await ctx.scheduler.list_active(paired_qq.key())) == 1
        assert await ctx.scheduler.list_active(comp_ch.key()) == []
