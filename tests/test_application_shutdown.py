import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


async def test_failed_component_does_not_skip_other_shutdown_steps(tmp_path, monkeypatch):
    from botheart.config import settings

    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    from botheart.main import _teardown

    called = []

    async def bad_stop():
        raise RuntimeError('fixture shutdown failure')

    async def record(name):
        called.append(name)

    ctx = SimpleNamespace(
        reading_scheduler=SimpleNamespace(stop=bad_stop, cancel=AsyncMock()), _tasks=[], initiator=None,
        scheduler=SimpleNamespace(stop=lambda: record('scheduler')),
        orchestrator=SimpleNamespace(stop=lambda: record('orchestrator')),
        approval=SimpleNamespace(stop=lambda: record('approval')),
        plugins=SimpleNamespace(shutdown=lambda: record('plugins')), sandbox=None,
        adapters=SimpleNamespace(all=lambda: ()), napcat_manager=None,
        _persist_usage=lambda: record('usage'), db=SimpleNamespace(close=lambda: record('db')),
        _usage_restored=True,
    )
    await _teardown(ctx)
    assert called == ['scheduler', 'orchestrator', 'approval', 'plugins', 'usage', 'db']


async def test_failed_build_closes_database_without_persisting_unrestored_usage(tmp_path, monkeypatch):
    from botheart.config import settings

    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    from botheart import main

    persist_usage = AsyncMock()
    ctx = None

    async def fail_after_opening_database(context):
        nonlocal ctx
        ctx = context
        await ctx.db.init()
        raise RuntimeError('fixture startup failure')

    monkeypatch.setattr(main, '_build', fail_after_opening_database)
    monkeypatch.setattr(main.AppContext, '_persist_usage', persist_usage)
    app = main.create_app()
    with pytest.raises(RuntimeError, match='fixture startup failure'):
        async with app.router.lifespan_context(app):
            pytest.fail('lifespan should fail before yielding')

    assert ctx.napcat_manager is None
    assert ctx.db._conn is None
    persist_usage.assert_not_awaited()


async def test_timed_out_reading_is_cancelled_before_db_close(tmp_path, monkeypatch):
    from botheart.agent.reading.autonomous_scheduler import AutonomousReadingScheduler
    from botheart.config import settings

    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    from botheart import main

    monkeypatch.setattr(main, '_SHUTDOWN_TIMEOUT', 0.05)
    started = asyncio.Event()
    actions = []

    async def reading():
        started.set()
        try:
            await asyncio.Future()
        finally:
            actions.append('reading finished')

    async def record(name):
        actions.append(name)

    reading_scheduler = AutonomousReadingScheduler(reading, interval_seconds=0.001)
    await reading_scheduler.start()
    await asyncio.wait_for(started.wait(), timeout=1)
    ctx = SimpleNamespace(
        reading_scheduler=reading_scheduler, _tasks=[], initiator=None,
        scheduler=None, orchestrator=None, approval=None, plugins=None, sandbox=None,
        adapters=None, napcat_manager=None, _usage_restored=True,
        _persist_usage=lambda: record('usage'), db=SimpleNamespace(close=lambda: record('db')),
    )
    await asyncio.wait_for(main._teardown(ctx), timeout=1)
    assert actions == ['reading finished', 'usage', 'db']


async def test_plugin_teardown_hooks_run_before_database_close(tmp_path, monkeypatch):
    from botheart.config import settings
    from botheart.plugins import PluginContext

    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    from botheart import main

    plugin_dir = tmp_path / 'plugins'
    plugin_dir.mkdir()
    (plugin_dir / 'fixture_shutdown.py').write_text(
        'from botheart.plugins.base import BotPlugin\n'
        'plugin = BotPlugin("fixture_shutdown")\n'
        'async def teardown(ctx):\n'
        '    await ctx.db.execute("INSERT INTO kv VALUES (?, ?)", ("shutdown-fixture", "closed"))\n'
        'plugin._teardown = teardown\n', encoding='utf-8',
    )
    ctx = main.AppContext()
    await ctx.db.init()
    ctx.plugins.ctx_builder = lambda: PluginContext(ctx.bus, ctx.db, None, None, None)
    await ctx.plugins.load_all()

    await main._teardown(ctx)

    assert ctx.db._conn is None
    await ctx.db.init()
    try:
        assert await ctx.db.query_one('SELECT value FROM kv WHERE key=?', ('shutdown-fixture',)) == {'value': 'closed'}
    finally:
        await ctx.db.close()


async def test_disabled_napcat_does_not_assemble_adapter_or_manager(tmp_path, monkeypatch):
    from botheart.config import settings
    from botheart.schemas.message import Platform

    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    monkeypatch.setattr(settings, 'napcat_enabled', False)
    monkeypatch.setattr(settings, 'qqbot_enabled', False)
    monkeypatch.setattr(settings, 'sandbox_enabled', False)
    monkeypatch.setattr(settings, 'reading_enabled', False)
    monkeypatch.setattr(settings, 'llm_mock', True)
    monkeypatch.setattr(settings, 'admin_token', 'fixture-admin-access')
    from botheart import main

    monkeypatch.delenv('BOTHEART_DOCKER', raising=False)
    monkeypatch.setattr(main.ConsoleAdapter, 'start', AsyncMock())
    monkeypatch.setattr(main, '_initialize_vector', AsyncMock())
    ctx = main.AppContext()
    try:
        await main._build(ctx)
        assert ctx.adapters.get(Platform.QQ) is None
        assert ctx.adapters.get(Platform.QQBOT) is not None
        assert ctx.napcat_manager is None
    finally:
        await main._teardown(ctx)
