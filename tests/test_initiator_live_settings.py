import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from botheart.agent import initiator
from botheart.config import settings
from botheart.core import clock
from botheart.core.db import DB


@pytest.mark.parametrize(('hour', 'awake'), [(22, False), (23, True), (0, True), (7, True), (8, False)])
async def test_initiator_uses_a_live_switch_and_midnight_window(monkeypatch, hour, awake):
    checked = []

    async def query(_):
        checked.append(True)
        return []

    config = SimpleNamespace(initiator_enabled=False, initiator_wake_hour=23, initiator_sleep_hour=8,
                             initiator_interval_min=5, initiator_max_per_day=2)
    fixed = datetime(2030, 1, 1, hour)
    monkeypatch.setattr(initiator, 'now_local', lambda: fixed)
    scheduler = initiator.Initiator(None, 5, 2, 8, 20, db=SimpleNamespace(query=query), runtime_settings=config)
    await scheduler._run_round()
    assert not checked
    config.initiator_enabled = True
    await scheduler._run_round()
    assert checked == ([True] if awake else [])


@pytest.mark.parametrize('hour', [0, 8, 23])
async def test_initiator_equal_wake_and_sleep_hours_allow_all_day(monkeypatch, hour):
    checked = []

    async def query(_):
        checked.append(True)
        return []

    fixed = datetime(2030, 1, 1, hour)
    monkeypatch.setattr(initiator, 'now_local', lambda: fixed)
    scheduler = initiator.Initiator(None, 5, 2, 8, 8, db=SimpleNamespace(query=query))

    await scheduler._run_round()

    assert checked == [True]


async def test_initiator_kick_shortens_wait_after_live_settings_change(monkeypatch):
    checked = asyncio.Queue()

    async def query(_):
        checked.put_nowait(True)
        return []

    config = SimpleNamespace(initiator_enabled=True, initiator_wake_hour=8, initiator_sleep_hour=20,
                             initiator_interval_min=60, initiator_max_per_day=2)
    fixed = datetime(2030, 1, 1, 12)
    monkeypatch.setattr(initiator, 'now_local', lambda: fixed)
    scheduler = initiator.Initiator(None, 60, 2, 8, 20, db=SimpleNamespace(query=query), runtime_settings=config)

    await scheduler.start()
    try:
        assert await asyncio.wait_for(checked.get(), timeout=1)
        config.initiator_interval_min = 1
        scheduler.kick()
        assert await asyncio.wait_for(checked.get(), timeout=1)
    finally:
        await scheduler.stop()


async def test_initiator_reads_daily_limit_live_in_configured_timezone(tmp_path, monkeypatch):
    sent = []

    async def send(person, channel):
        sent.append((person.id, channel.channel_id))
        return True

    config = SimpleNamespace(initiator_enabled=True, initiator_wake_hour=0, initiator_sleep_hour=1,
                             initiator_interval_min=5, initiator_max_per_day=1)
    fixed = datetime(2029, 12, 31, 16, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(settings, 'timezone', 'Asia/Shanghai')
    monkeypatch.setattr(clock, 'datetime', SimpleNamespace(now=fixed.astimezone))
    db = DB(tmp_path / 'initiator.db')
    await db.init()
    try:
        await db.execute("INSERT INTO persons (id, name) VALUES ('person', 'Test Person')")
        await db.execute("INSERT INTO bindings (platform, external_id, person_id) VALUES ('qq', '123', 'person')")
        await db.execute("""INSERT INTO channels (key, platform, channel_type, channel_id, last_active)
                            VALUES ('qq:private:123', 'qq', 'private', '123', 1)""")
        await db.kv_set('init_count:person:2030-01-01', '1')
        scheduler = initiator.Initiator(send, 5, 2, 8, 20, db=db, runtime_settings=config)

        await scheduler._run_round()
        assert sent == []
        config.initiator_max_per_day = 2
        await scheduler._run_round()
        assert sent == [('person', '123')]
        assert await db.kv_get('init_count:person:2030-01-01') == '2'
    finally:
        await db.close()
