from datetime import datetime, timedelta
from types import SimpleNamespace
import time

from botheart.core.db import DB
from botheart.core.scheduler import SchedulerService
from botheart.life import ZONE, WINDOW, free_slots, read_busy
from botheart.plugins.builtin.agenda import change_personal_agenda, read_personal_agenda
from botheart.plugins.builtin.life_plan import _prepare_briefs, command
from botheart.schemas.message import ChatChannel, ChatMessage, ChannelType, Platform
from test_companion import companion_client, owner_headers


def test_free_slots_merge_overlaps_and_offer_two_times():
    assert free_slots(0, 120, 20, [(10, 25), (15, 35), (78, 81)]) == [(35, 55), (55, 75)]
    assert free_slots(0, 60, 20, [(-20, 80)]) == []


async def test_calendar_busy_is_private_and_revocation_invalidates_it(tmp_path):
    db = DB(tmp_path / 'life-busy.db')
    await db.init()
    try:
        owner = await owner_headers(db, 'owner')
        other = await owner_headers(db, 'other')
        now = int(time.time())
        start, end = now + 100, now + 500
        payload = {'intervals': [{'start': start, 'end': start + 100}, {'start': start + 60, 'end': end}]}
        path = '/companion/v1/calendar-busy'
        async with companion_client(db, None) as api:
            assert (await api.post(path, json=payload)).status_code == 401
            assert (await api.post(path, headers=owner, json={'intervals': [{'start': start, 'end': end, 'title': '私密'}]})).status_code == 422
            assert (await api.post(path, headers=owner, json={'intervals': [{'start': start, 'end': now + WINDOW + 1000}]})).status_code == 422
            reply = await api.post(path, headers=owner, json=payload)
            assert reply.json() == {'count': 1} and reply.headers['Cache-Control'] == 'no-store'
            assert (await read_busy(db, 'qqbot:private:owner', now))['intervals'] == [[start, end]]
            assert (await api.delete(path, headers=other)).status_code == 204
            assert await read_busy(db, 'qqbot:private:owner', now) is not None
            cleared = await api.delete(path, headers=owner)
            assert cleared.status_code == 204 and cleared.headers['Cache-Control'] == 'no-store'
            assert await read_busy(db, 'qqbot:private:owner', now) is None
            assert (await api.post(path, headers=owner, json={'intervals': []})).json() == {'count': 0}
            assert (await read_busy(db, 'qqbot:private:owner', now))['intervals'] == []
            assert (await api.delete('/companion/v1/device', headers=owner)).status_code == 204
            assert await read_busy(db, 'qqbot:private:owner', now) is None
    finally:
        await db.close()


async def test_life_commands_use_the_same_tasks_and_prepare_opt_in_digest(tmp_path):
    db = DB(tmp_path / 'life-plan.db')
    await db.init()
    try:
        chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
        await db.kv_set(chan.key(), '0')
        msg = ChatMessage(platform=chan.platform, channel=chan, sender_id='owner', sender_name='本人')
        scheduler = SchedulerService(db, None)
        replies = []

        async def owner(message):
            return message.sender_id == 'owner'

        async def reply(message, text, *, record_history=True):
            assert message is msg and record_history is True
            replies.append(text)

        ctx = SimpleNamespace(db=db, scheduler=scheduler, msg=msg, is_owner=owner, reply=reply, send_permission=None)
        now = datetime.now(ZONE)
        arrival = (now + timedelta(days=1)).replace(hour=16, minute=0, second=0, microsecond=0)
        when = arrival.strftime('%Y-%m-%d %H:%M')
        await command(ctx, msg, f'添加待办 {when} 30 交材料')
        task, = (await read_personal_agenda(db, chan.key()))['events'].values()
        assert task['deadline'] and '截止' in replies[-1]
        assert '截止' in (await scheduler.list_active(chan.key()))[0]['content']
        await command(ctx, msg, '待办')
        assert '交材料' in replies[-1]
        await command(ctx, msg, f'出门 {when} 30 10 医院')
        assert '15:20' in replies[-1] and '登记出门' in replies[-1]
        assert len((await read_personal_agenda(db, chan.key()))['events']) == 1
        await command(ctx, msg, f'登记出门 {when} 30 10 医院')
        assert len((await read_personal_agenda(db, chan.key()))['events']) == 2
        await command(ctx, msg, f'空档 {arrival:%Y-%m-%d} 15:00 18:00 60')
        assert '16:00–17:00' in replies[-1]
        await command(ctx, msg, '简报开启 21:30')
        scheduled = datetime.combine(now.date(), datetime.min.time(), ZONE).replace(hour=21, minute=28)
        await _prepare_briefs(ctx, int(scheduled.timestamp()))
        digest, = [row for row in await scheduler.list_active(chan.key()) if row['origin'] == 'life-brief']
        assert '交材料' in digest['content'] and '出门去医院' in digest['content']
        await command(ctx, msg, '简报关闭')
        assert all(row['origin'] != 'life-brief' for row in await scheduler.list_active(chan.key()))
        async with db.transaction():
            await change_personal_agenda(db, scheduler, chan.key(), 'complete', task['id'], '', '', None)
        await command(ctx, msg, '待办')
        assert '没有未完成' in replies[-1]
        await command(ctx, msg, '添加待办 - 买洗衣液')
        flexible = next(row for row in (await read_personal_agenda(db, chan.key()))['events'].values()
                        if row['title'] == '买洗衣液')
        assert flexible['starts_at'] is None and flexible['minutes'] is None
        await command(ctx, msg, '待办')
        assert '无截止时间 · 买洗衣液' in replies[-1]
        assert len(await scheduler.list_active(chan.key())) == 1
    finally:
        await db.close()


async def test_morning_brief_evening_early_class_warning_and_tool(tmp_path, monkeypatch):
    import json
    from botheart.config import settings
    from botheart.life import early_class_warning
    from botheart.plugins.builtin.life_plan import daily_brief_tool
    from botheart.tasks import TaskStore

    db = DB(tmp_path / 'rich-brief.db')
    await db.init()
    try:
        chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
        await db.kv_set(chan.key(), '0')
        msg = ChatMessage(platform=chan.platform, channel=chan, sender_id='owner', sender_name='本人')
        scheduler = SchedulerService(db, None)
        replies = []

        async def owner(message):
            return message.sender_id in ('owner', 'app-dev')

        async def reply(message, text, *, record_history=True):
            replies.append(text)

        ctx = SimpleNamespace(db=db, scheduler=scheduler, msg=msg, is_owner=owner, reply=reply, send_permission=None)

        now = datetime.now(ZONE)
        tomorrow = now.date() + timedelta(days=1)
        early_start = datetime.combine(tomorrow, datetime.min.time(), ZONE).replace(hour=8, minute=0)
        async with db.transaction():
            await change_personal_agenda(
                db, scheduler, chan.key(), 'add', 'early-class-1',
                '高等数学', early_start.isoformat(), 15, None,
            )

        # Open task on task board
        store = TaskStore(db)
        await store.init()
        await store.create(title='提交实验报告', priority='high', created_by='owner', created_by_name='本人')

        # Automation status KV
        today_iso = now.date().isoformat()
        monkeypatch.setattr(settings, 'douyin_recovery_owner_channel', chan.key())
        monkeypatch.setattr(settings, 'douyin_recovery_socket', '/tmp/dy.sock')
        monkeypatch.setattr(settings, 'anyrouter_owner_channel', chan.key())
        monkeypatch.setattr(settings, 'anyrouter_relay_socket', '/tmp/ar.sock')
        await db.kv_set('douyin:streak:notified_date', today_iso)
        await db.kv_set('anyrouter:notified_date', today_iso)

        # Verify early_class_warning helper directly
        events_only = [{'title': '高等数学', 'starts_at': early_start.isoformat(), 'location': '三教201'}]
        warn = early_class_warning(events_only, tomorrow)
        assert warn is not None and warn['time'] == '08:00' and warn['title'] == '高等数学'
        assert early_class_warning([{'title': '截止作业', 'starts_at': early_start.isoformat(), 'deadline': True}], tomorrow) is None

        # Evening brief command includes 早八预警 + 任务板 + 自动化状态
        await command(ctx, msg, '晚报')
        evening_text = replies[-1]
        assert '早八预警' in evening_text
        assert '08:00' in evening_text and '高等数学' in evening_text
        assert '提交实验报告' in evening_text
        assert '今日火花已续' in evening_text
        assert '今日已签到' in evening_text

        # Morning scheduled brief
        await command(ctx, msg, '晨报开启 07:30')
        assert '07:30' in replies[-1]
        morning_ts = int(datetime.combine(now.date(), datetime.min.time(), ZONE).replace(hour=7, minute=28).timestamp())
        await _prepare_briefs(ctx, morning_ts)
        morning_jobs = [row for row in await scheduler.list_active(chan.key()) if row['origin'] == 'life-morning-brief']
        assert len(morning_jobs) == 1
        assert '提交实验报告' in morning_jobs[0]['content']
        await command(ctx, msg, '晨报关闭')
        assert all(row['origin'] != 'life-morning-brief' for row in await scheduler.list_active(chan.key()))

        # Companion App LLM tool works via paired_qq
        app_chan = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id='app-dev')
        app_msg = ChatMessage(platform=Platform.COMPANION, channel=app_chan, sender_id='app-dev',
                              sender_name='我', paired_qq=chan)
        app_ctx = SimpleNamespace(db=db, scheduler=scheduler, msg=app_msg, is_owner=owner)
        tool_out = json.loads(await daily_brief_tool(app_ctx, day='tomorrow'))
        assert tool_out['has_early_class'] is True
        assert tool_out['early_class']['time'] == '08:00'
        assert '早八预警' in tool_out['brief']
    finally:
        await db.close()
