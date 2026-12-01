import sys

import pytest

from botheart.config import settings
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.plugins import PluginContext, PluginLoader


FAILING_PLUGIN = '''
from botheart.plugins.base import BotPlugin

plugin = BotPlugin("fixture_error")

@plugin.tool("fixture_tool", description="Fixture tool", parameters={"type": "object"})
async def tool(ctx):
    return "ok"

@plugin.setup
async def setup(ctx):
    raise RuntimeError("fixture setup failed")

@plugin.teardown
async def teardown(ctx):
    await ctx.db.execute("INSERT INTO cleanup DEFAULT VALUES")
'''


@pytest.fixture
async def plugin_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    source = tmp_path / 'plugins'
    source.mkdir()
    path = source / 'fixture_error.py'
    path.write_text(FAILING_PLUGIN, encoding='utf-8')
    db = DB(tmp_path / 'plugins.db')
    await db.init()
    await db.execute('CREATE TABLE cleanup (id INTEGER PRIMARY KEY)')
    bus = EventBus()
    loader = PluginLoader(db, lambda: PluginContext(bus, db, None, None, None))
    try:
        yield loader, db, path
    finally:
        await loader.shutdown()
        await db.close()


def _status(loader):
    return next(row for row in loader.list_plugins() if row['name'] == 'fixture_error')


async def test_failed_plugin_setup_does_not_block_healthy_plugins(plugin_fixture):
    loader, db, _ = plugin_fixture
    await loader.load_all()
    assert _status(loader)['status'] == 'setup_failed'
    assert _status(loader)['error'] == 'RuntimeError: fixture setup failed'
    assert loader.is_allowed('calc', None)
    assert not loader.is_allowed('fixture_error', None)
    assert 'fixture_tool' not in {tool['function']['name'] for tool in loader.get_tools()}
    assert await db.query_one('SELECT COUNT(*) AS n FROM cleanup') == {'n': 1}


async def test_enable_failure_keeps_plugin_disabled_and_reports_cause(plugin_fixture):
    loader, db, path = plugin_fixture
    await db.execute('INSERT INTO plugin_state(plugin, enabled) VALUES (?, 0)', ('fixture_error',))
    await loader.load_all()
    with pytest.raises(ValueError, match='RuntimeError: fixture setup failed'):
        await loader.set_enabled('fixture_error', True)
    assert await db.query_one('SELECT enabled FROM plugin_state WHERE plugin=?', ('fixture_error',)) == {'enabled': 0}
    assert _status(loader)['status'] == 'setup_failed'

    path.write_text(FAILING_PLUGIN.replace('raise RuntimeError("fixture setup failed")', 'return None'), encoding='utf-8')
    await loader.reload('fixture_error')
    await loader.set_enabled('fixture_error', True)
    assert _status(loader)['enabled'] is True
    assert _status(loader)['status'] == 'ok'
    assert _status(loader)['error'] is None
    assert loader.is_allowed('fixture_error', None)


@pytest.mark.parametrize('invalid_source, error_type', [
    ('def broken(', SyntaxError),
    ('plugin = object()', ValueError),
])
async def test_reload_keeps_old_plugin_if_replacement_is_invalid(plugin_fixture, invalid_source, error_type):
    loader, db, path = plugin_fixture
    path.write_text(FAILING_PLUGIN.replace('raise RuntimeError("fixture setup failed")', 'return None'), encoding='utf-8')
    await loader.load_all()
    old_module = sys.modules['botheart_user_plugins.fixture_error']
    path.write_text(invalid_source, encoding='utf-8')
    with pytest.raises(error_type):
        await loader.reload('fixture_error')
    assert sys.modules['botheart_user_plugins.fixture_error'] is old_module
    assert 'fixture_tool' in {tool['function']['name'] for tool in loader.get_tools()}
    assert await db.query_one('SELECT COUNT(*) AS n FROM cleanup') == {'n': 0}


async def test_reload_recovers_failed_enabled_plugin(plugin_fixture):
    loader, db, path = plugin_fixture
    await loader.load_all()
    path.write_text(FAILING_PLUGIN.replace('raise RuntimeError("fixture setup failed")', 'return None'), encoding='utf-8')
    await loader.reload('fixture_error')
    assert _status(loader)['status'] == 'ok'
    assert _status(loader)['error'] is None
    assert 'fixture_tool' in {tool['function']['name'] for tool in loader.get_tools()}
    assert await db.query_one('SELECT COUNT(*) AS n FROM cleanup') == {'n': 1}


async def test_panel_retries_failed_enabled_plugin(tmp_path, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from botheart.main import create_app

    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    monkeypatch.setattr(settings, 'admin_token', 'fixture-token')
    monkeypatch.setattr(settings, 'sandbox_enabled', False)
    monkeypatch.setattr(settings, 'napcat_enabled', False)
    monkeypatch.setattr(settings, 'llm_mock', True)
    source = tmp_path / 'plugins'
    source.mkdir()
    (source / 'fixture_retry.py').write_text('''
from botheart.config import settings
from botheart.plugins.base import BotPlugin

plugin = BotPlugin("fixture_retry")

@plugin.setup
async def setup(ctx):
    if not (settings.data_dir / "ready").exists():
        raise RuntimeError("等待依赖")
''', encoding='utf-8')
    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                               headers={'Authorization': 'Bearer fixture-token'}) as client:
            rows = (await client.get('/api/plugins')).json()
            failed = next(row for row in rows if row['name'] == 'fixture_retry')
            assert failed['enabled'] and failed['status'] == 'setup_failed'
            assert '等待依赖' in failed['error']
            (tmp_path / 'ready').touch()
            response = await client.post('/api/plugins/fixture_retry/toggle?enabled=true')
            assert response.status_code == 200 and response.json()['enabled'] is True
            rows = (await client.get('/api/plugins')).json()
            recovered = next(row for row in rows if row['name'] == 'fixture_retry')
            assert recovered['status'] == 'ok' and recovered['error'] is None
