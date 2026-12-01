import asyncio
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from botheart.config import settings
from botheart.core.clock import from_ts
from botheart.core.db import DB
from botheart.core.scheduler import SchedulerService, _next_at
from botheart.plugins.builtin import reminder
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform


CHANNEL = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.GROUP, channel_id='reminder-test')
KEY = CHANNEL.key()


class Adapter:
    connected = True

    def __init__(self):
        self.calls = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def get_profile(self):
        return SimpleNamespace(connected=self.connected)

    async def send(self, channel, segments):
        self.calls.append((channel, segments))
        self.entered.set()
        await self.release.wait()
        return SimpleNamespace(segments=[], group_msg_id='')


@pytest.fixture
async def scheduler(tmp_path):
    db = DB(tmp_path / 'reminders.db')
    await db.init()
    await db.kv_set(KEY, '0')
    adapter = Adapter()
    service = SchedulerService(db, SimpleNamespace(get=lambda platform: adapter))
    try:
        yield service, adapter
    finally:
        await db.close()


@pytest.mark.parametrize('unavailable', ['gate', 'adapter'])
async def test_readiness_lost_after_tick_snapshot_leaves_occurrence_unclaimed(scheduler, monkeypatch, unavailable):
    service, adapter = scheduler
    adapter.release.set()
    rid = await service.add_once(KEY, time.time() - 1, 'check gate', 'owner')
    transaction = service.db.transaction

    @asynccontextmanager
    async def revoked_transaction():
        if unavailable == 'gate':
            await service.db.kv_set(KEY, '1')
        else:
            adapter.connected = False
        async with transaction():
            yield

    with monkeypatch.context() as patch:
        patch.setattr(service.db, 'transaction', revoked_transaction)
        await service._fire_due()
    assert [row['id'] for row in await service.list_active(KEY)] == [rid]
    assert await service.db.query('SELECT * FROM reminder_deliveries') == []
    assert adapter.calls == []

    await service.db.kv_set(KEY, '0')
    adapter.connected = True
    await service._fire_due()
    assert len(adapter.calls) == 1


async def test_cancel_after_tick_snapshot_prevents_send(scheduler, monkeypatch):
    service, adapter = scheduler
    adapter.release.set()
    rid = await service.add_once(KEY, time.time() - 1, 'cancel before claim', 'owner')
    fire_occurrence = service._fire_occurrence

    async def cancel_then_claim(task_id, at, now, today):
        assert await service.cancel(task_id, KEY)
        await fire_occurrence(task_id, at, now, today)

    monkeypatch.setattr(service, '_fire_occurrence', cancel_then_claim)
    await service._fire_due()
    assert adapter.calls == []
    assert await service.db.query('SELECT * FROM reminder_deliveries') == []
    assert (await service.db.query_one('SELECT status FROM scheduled_tasks WHERE id=?', (rid,)))['status'] == 'cancelled'


@pytest.mark.parametrize('kind', ['daily', 'recurring'])
async def test_cancel_loses_while_recurring_occurrence_is_in_flight(scheduler, kind):
    service, adapter = scheduler
    now = time.time()
    at = now - 2
    clock = from_ts(now).strftime('%H:%M')
    if kind == 'daily':
        rid = await service.add_daily(KEY, clock, 'daily', 'owner')
    else:
        rid = await service.add_recurring(KEY, clock, list(range(1, 8)), '', 'recurring', 'owner')
        await service.db.execute('UPDATE scheduled_tasks SET run_at=? WHERE id=?', (at, rid))
    firing = asyncio.create_task(service._fire_due())
    try:
        await asyncio.wait_for(adapter.entered.wait(), 2)
        assert not await service.cancel(rid, KEY)
    finally:
        adapter.release.set()
        await firing
    assert await service.cancel(rid, KEY)
    assert len(adapter.calls) == 1


@pytest.mark.parametrize('interrupted', [False, True])
async def test_once_unknown_is_done_visible_and_only_manually_resent(scheduler, interrupted):
    service, adapter = scheduler
    at = time.time() - 1
    rid = await service.add_once(KEY, at, 'verify delivery', 'owner')
    if interrupted:
        await service.start()
        try:
            await asyncio.wait_for(adapter.entered.wait(), 2)
        finally:
            await service.stop()
    else:
        adapter.release.set()
        await service._fire_due()
    restarted = SchedulerService(service.db, service.adapters)
    await restarted._fire_due()
    rows = await restarted.delivery_history(KEY, at - 1, time.time() + 1)
    assert [(row['reminder_id'], row['state']) for row in rows] == [(rid, 'unknown')]
    assert (await service.db.query_one('SELECT status FROM scheduled_tasks WHERE id=?', (rid,)))['status'] == 'done'
    assert len(adapter.calls) == 1
    assert await restarted.reschedule_unknown_once(KEY, rid, 'owner')
    assert not await restarted.reschedule_unknown_once(KEY, rid, 'owner')
    adapter.release.set()
    await restarted._fire_due()
    assert len(adapter.calls) == 2


async def test_source_rows_are_labeled_and_direct_users_to_source(scheduler):
    service, _ = scheduler
    ctx = SimpleNamespace(scheduler=service, msg=SimpleNamespace(channel=CHANNEL), person_id_of=None)
    now = time.time()

    async def allowed(key):
        return key == KEY

    service.source_permissions['personal-agenda'] = allowed
    await service.add_once(KEY, now + 60, 'manual', 'owner')
    await service.replace_source(KEY, 'personal-agenda', {'event': (now + 120, 'event')}, now + 300, now=now)
    source = next(row for row in await service.list_active(KEY) if row['origin'])
    listing = await reminder._list(ctx)
    assert '手动提醒' in listing
    assert '个人日程' in listing
    for response in (
        await reminder._cancel(ctx, source['id']),
        await reminder._manage(ctx, source['id'], 'update', content='changed'),
        await reminder._manage(ctx, source['id'], 'skip_next'),
    ):
        assert '个人日程' in response
        assert '管理' in response
    assert any(row['id'] == source['id'] for row in await service.list_active(KEY))


def test_recurring_rule_uses_configured_day_and_inclusive_cutoff(monkeypatch):
    monkeypatch.setattr(settings, 'timezone', 'Asia/Shanghai')
    before = datetime(2026, 11, 29, 23, 59, tzinfo=timezone.utc).timestamp()
    occurrence = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc).timestamp()
    assert _next_at('08:00', '1', '2026-11-30', before) == occurrence
    assert _next_at('08:00', '1', '2026-11-29', before) is None


async def test_schedule_and_update_parse_wall_time_in_configured_timezone(scheduler, monkeypatch):
    service, _ = scheduler
    monkeypatch.setattr(settings, 'timezone', 'Asia/Shanghai')
    ctx = SimpleNamespace(scheduler=service, msg=SimpleNamespace(channel=CHANNEL, sender_name='owner'), person_id_of=None)

    result = await reminder._schedule(ctx, content='check local time', run_at='2099-11-30 08:00')
    assert '2099-11-30 08:00' in result
    row, = await service.list_active(KEY)
    assert row['run_at'] == datetime(2099, 11, 30, 0, 0, tzinfo=timezone.utc).timestamp()
    result = await reminder._manage(ctx, row['id'], 'update', run_at='2099-11-30 09:00')
    assert '2099-11-30 09:00' in result
    row, = await service.list_active(KEY)
    assert row['run_at'] == datetime(2099, 11, 30, 1, 0, tzinfo=timezone.utc).timestamp()


async def test_group_reminder_policy_observes_without_blocking(scheduler, caplog):
    from botheart.plugins.base import PluginContext
    from botheart.schemas.message import ChatMessage

    service, _ = scheduler
    ctx = PluginContext(None, service.db, None, None, None, scheduler=service)

    async def resolve(msg):
        return msg.sender_id

    async def is_owner(msg):
        return msg.sender_id == 'owner'

    def use_member(member):
        ctx.msg = ChatMessage(platform=CHANNEL.platform, channel=CHANNEL,
                              sender_id=member, sender_name='同名群友')

    ctx.person_id_of = resolve
    ctx.is_owner_fn = is_owner
    use_member('member-a')
    for index in range(6):
        assert '已登记' in await reminder._schedule(ctx, content=f'提醒 {index}', delay_minutes=10)
    assert caplog.text.count('would_deny action=create reason=member_quota') == 1
    rows = await service.list_active(KEY)
    assert {row['created_by_id'] for row in rows} == {'member-a'}

    use_member('member-b')
    assert '已修改' in await reminder._manage(ctx, rows[0]['id'], 'update', content='新内容')
    assert '已取消' in await reminder._cancel(ctx, rows[1]['id'])
    assert 'would_deny action=update reason=not_creator' in caplog.text
    assert 'would_deny action=cancel reason=not_creator' in caplog.text

    caplog.clear()
    use_member('owner')
    assert '已取消' in await reminder._cancel(ctx, rows[2]['id'])
    assert 'would_deny' not in caplog.text


async def test_companion_reminders_manage_the_calling_devices_paired_qq_channel(scheduler):
    service, adapter = scheduler
    companion = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id='person')
    paired = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='paired')
    other = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id='other')
    await service.db.kv_set(paired.key(), '0')
    ctx = SimpleNamespace(scheduler=service, person_id_of=None,
                          msg=ChatMessage(platform=companion.platform, channel=companion, sender_id='person',
                                          sender_name='owner', paired_qq=paired))
    now = time.time()
    other_id = await service.add_once(other.key(), now + 60, '另一配对的提醒', 'owner')
    legacy_id = await service.add_once(companion.key(), now + 60, '旧版 App 提醒', 'owner')
    answer = await reminder._schedule(ctx, content='新的 App 提醒', delay_minutes=1)
    assert '配对的 QQ 私聊' in answer
    scheduled, = await service.list_active(paired.key())
    rid = scheduled['id']
    listing = await reminder._list(ctx)
    assert rid in listing and legacy_id in listing and '配对的 QQ 私聊' in listing
    assert other_id not in listing
    assert '未取消' in await reminder._cancel(ctx, other_id)
    assert '已取消' in await reminder._cancel(ctx, legacy_id)
    assert '已修改' in await reminder._manage(ctx, rid, 'update', content='修改后的提醒')
    await service.db.execute('UPDATE scheduled_tasks SET run_at=? WHERE id=?', (now - 1, rid))
    adapter.release.set()
    await service._fire_due()
    (destination, segments), = adapter.calls
    assert destination == paired and '修改后的提醒' in segments[0].data['text']
    assert rid in await reminder._history(ctx, from_ts(now).date().isoformat())
    second = await reminder._schedule(ctx, content='另一条 App 提醒', delay_minutes=1)
    assert '已登记' in second
    pending, = await service.list_active(paired.key())
    assert '已取消' in await reminder._cancel(ctx, pending['id'])


@pytest.mark.parametrize('first_outcome', ['already_offline', 'went_offline', 'unknown', 'blocked', 'window_expired'])
async def test_qq_source_reminder_retries_only_known_offline_within_window(scheduler, monkeypatch, first_outcome):
    service, adapter = scheduler
    at = time.time() + 10
    clock = [at + 1]
    monkeypatch.setattr('botheart.core.scheduler.time.time', lambda: clock[0])
    now = at - 10
    sent = []

    async def allowed(key):
        return key == KEY

    async def send_proactive(channel, segments):
        sent.append((channel, segments))
        if len(sent) == 1 and first_outcome in ('went_offline', 'unknown', 'blocked'):
            return SimpleNamespace(channel=channel, segments=[], group_msg_id='',
                                   delivery_offline=first_outcome == 'went_offline',
                                   delivery_blocked=first_outcome == 'blocked')
        return SimpleNamespace(channel=channel, segments=segments, group_msg_id='confirmed')

    adapter.send_proactive = send_proactive
    adapter.release.set()
    adapter.connected = first_outcome not in ('already_offline', 'window_expired')
    service.source_permissions['personal-agenda'] = allowed
    await service.replace_source(KEY, 'personal-agenda', {'event': (at, '交作业')}, at + 90, now=now)
    await service._fire_due()
    if first_outcome in ('already_offline', 'went_offline', 'window_expired'):
        assert await service.delivery_history(KEY, now, at + 120) == []
        assert len(await service.list_active(KEY)) == 1

    clock[0] = at + (91 if first_outcome == 'window_expired' else 40)
    adapter.connected = True
    restarted = SchedulerService(service.db, service.adapters)
    restarted.source_permissions['personal-agenda'] = allowed
    await restarted._fire_due()
    await restarted._fire_due()
    assert not adapter.calls
    records = await restarted.delivery_history(KEY, now, at + 120)
    assert [(record['state'], record['receipt']) for record in records] == {
        'already_offline': [('sent', 'confirmed')], 'went_offline': [('sent', 'confirmed')],
        'unknown': [('unknown', '')], 'blocked': [('blocked', '')], 'window_expired': [('stale', '')],
    }[first_outcome]
    attempts = {'already_offline': 1, 'went_offline': 2, 'unknown': 1, 'blocked': 1, 'window_expired': 0}
    assert len(sent) == attempts[first_outcome]


async def test_manual_reminder_uses_proactive_api_when_available(scheduler):
    service, adapter = scheduler
    adapter.release.set()

    async def send_proactive(channel, segments):
        return SimpleNamespace(channel=channel, segments=segments, group_msg_id='proactive-receipt')

    adapter.send_proactive = send_proactive
    at = time.time() - 1
    await service.add_once(KEY, at, '主动投递', 'owner')
    await service._fire_due()
    delivery, = await service.delivery_history(KEY, at - 1, time.time() + 1)
    assert delivery['state'] == 'sent' and delivery['receipt'] == 'proactive-receipt'
    assert not adapter.calls


@pytest.mark.parametrize('retimed', [False, True])
async def test_source_changed_during_known_offline_send_keeps_latest_schedule(scheduler, retimed):
    service, adapter = scheduler
    now = time.time()
    at = now - 1
    replacement = {'event': (now + 60, '修改后日程')} if retimed else {}

    async def allowed(key):
        return key == KEY

    async def send_proactive(channel, segments):
        adapter.calls.append((channel, segments))
        adapter.entered.set()
        await adapter.release.wait()
        return SimpleNamespace(channel=channel, segments=[], group_msg_id='', delivery_offline=True)

    adapter.send_proactive = send_proactive
    service.source_permissions['personal-agenda'] = allowed
    async with service.db.transaction():
        await service.replace_source(KEY, 'personal-agenda', {'event': (at, '已删除日程')}, now + 90, now=at - 1)
    dispatch = asyncio.create_task(service._fire_due())
    try:
        await asyncio.wait_for(adapter.entered.wait(), 2)
        async with service.db.transaction():
            await service.replace_source(KEY, 'personal-agenda', replacement, now + 90, now=now)
    finally:
        adapter.release.set()
        await dispatch
    await service._fire_due()
    assert len(adapter.calls) == 1
    assert [(row['run_at'], row['content']) for row in await service.list_active(KEY)] == (
        [(now + 60, '修改后日程')] if retimed else []
    )
    assert await service.delivery_history(KEY, at - 1, now + 90) == []
