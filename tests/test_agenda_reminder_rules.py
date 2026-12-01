import json
from datetime import timedelta

from botheart.config import settings
from botheart.plugins.builtin.agenda import agenda, change_personal_agenda
from botheart.ysu.agenda import read, refresh
from test_agenda import _agenda_context


def rule(first, last, clock):
    return {'from_days_before': first, 'to_days_before': last, 'clock': clock}


async def confirm(ctx, say, proposal):
    code = proposal['confirmation']
    say(f'确认日程 {code}')
    return await agenda(ctx, 'confirm', event_id=code)


async def test_migrate_countdown_and_outbound_slots_then_follow_campus_reschedule(tmp_path, monkeypatch):
    async with _agenda_context(tmp_path) as (ctx, say, tomorrow):
        say('为考试设置倒计时和出门提醒')
        channel = ctx.msg.channel.key()
        monkeypatch.setattr(settings, 'ysu_owner_channel', channel)
        start = tomorrow + timedelta(days=14)
        old_times = [start - timedelta(days=2, hours=-6), start - timedelta(days=1, hours=-6),
                     start - timedelta(hours=2)]
        raw = dict(version=1, term='2026-2027-1', events=[
            dict(title='测试考试', starts_at=start.isoformat(), kind='exam', location='A301')])
        await refresh(ctx.scheduler, channel, json.dumps(raw))
        exam, = (await read(ctx.db, channel))['events']
        ids = [await ctx.scheduler.add_once(channel, at.timestamp(), '测试考试倒计时', 'owner') for at in old_times]
        temporary = await ctx.scheduler.add_once(channel, old_times[0].timestamp(), '去喝水', 'owner')
        rules = [rule(2, 1, '20:00'), rule(0, 0, '12:00')]
        wrong = await agenda(ctx, 'rules', event_id=exam['id'], reminder_rules=rules, migrate_ids=[temporary])
        assert 'error' in wrong
        proposal = await agenda(ctx, 'rules', event_id=exam['id'], reminder_rules=rules, migrate_ids=ids)
        assert {row['id'] for row in await ctx.scheduler.list_active(channel)} == {*ids, temporary}
        assert (await confirm(ctx, say, proposal))['migrated'] == 3
        rows = await ctx.scheduler.list_active(channel)
        assert {row['id'] for row in rows if not row['origin']} == {temporary}
        assert {row['run_at'] for row in rows if row['origin']} == {at.timestamp() for at in old_times}
        raw['events'][0]['starts_at'] = (start + timedelta(days=1)).isoformat()
        await refresh(ctx.scheduler, channel, json.dumps(raw))
        moved, = (await read(ctx.db, channel))['events']
        assert moved['reminder_rules'] == rules
        assert {row['run_at'] for row in await ctx.scheduler.list_active(channel) if row['origin']} == {
            (at + timedelta(days=1)).timestamp() for at in old_times}
        say(f'跳过 {moved["id"]}')
        assert (await agenda(ctx, 'cancel', event_id=moved['id']))['changed']
        assert [row['id'] for row in await ctx.scheduler.list_active(channel)] == [temporary]


async def test_personal_rules_preserved_by_app_edit_and_cleared_by_completion(tmp_path):
    async with _agenda_context(tmp_path) as (ctx, say, tomorrow):
        say('设置日程提醒')
        channel = ctx.msg.channel.key()
        start = tomorrow + timedelta(days=5)
        args = ctx.db, ctx.scheduler, channel
        event = await change_personal_agenda(*args, 'add', 'event', '交作业', start.isoformat(), 30)
        proposal = await agenda(ctx, 'rules', event_id=event['id'], reminder_rules=[rule(2, 1, '20:00')])
        assert (await confirm(ctx, say, proposal))['changed']
        moved = start + timedelta(days=2)
        await change_personal_agenda(*args, 'update', 'event', '交作业', moved.isoformat(), 30)
        assert {row['run_at'] for row in await ctx.scheduler.list_active(channel)} == {
            (moved - timedelta(days=2, hours=-6)).timestamp(),
            (moved - timedelta(days=1, hours=-6)).timestamp(),
            (moved - timedelta(minutes=30)).timestamp(),
        }
        await change_personal_agenda(*args, 'complete', 'event', '', '', None)
        assert await ctx.scheduler.list_active(channel) == []
