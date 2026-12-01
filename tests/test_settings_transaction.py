import asyncio
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest

from botheart.config import Settings
from botheart.web import WebDeps, create_web_app
from botheart.web import api


async def test_failed_settings_patch_keeps_runtime_and_disk_unchanged(tmp_path, monkeypatch):
    target = tmp_path / 'fixture-settings'
    target.write_text('BOTHEART_HISTORY_TURNS=20\n', encoding='utf-8')
    monkeypatch.setattr(api, 'ENV_PATH', target)
    settings = Settings(history_turns=20, admin_token='fixture-admin-access', _env_file=None)
    app = create_web_app(WebDeps(db=None, llm=SimpleNamespace(), settings=settings))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                           headers={'Authorization': 'Bearer fixture-admin-access'}) as client:
        response = await client.put('/api/settings', json={'history_turns': 30, 'memory_core_max': 0})
    assert response.status_code == 422
    assert settings.history_turns == 20
    assert target.read_text(encoding='utf-8') == 'BOTHEART_HISTORY_TURNS=20\n'


async def test_settings_report_effects_and_have_durable_restart_values(tmp_path, monkeypatch):
    target = tmp_path / '.env'
    napcat = tmp_path / 'docker' / '.env'
    napcat.parent.mkdir()
    napcat.write_text('# keep this\nNAPCAT_UID=1000\n\nNAPCAT_QQ=12345\n', encoding='utf-8')
    monkeypatch.setattr(api, 'ENV_PATH', target)
    monkeypatch.setattr(api, 'NAPCAT_ENV_PATH', napcat)
    settings = Settings(admin_token='fixture-admin-access', napcat_enabled=True, growth_enabled=False, _env_file=None)
    app = create_web_app(WebDeps(db=None, llm=SimpleNamespace(), settings=settings))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                           headers={'Authorization': 'Bearer fixture-admin-access'}) as client:
        response = await client.put('/api/settings', json={
            'napcat_qq': '', 'napcat_enabled': False, 'weixin_enabled': True,
            'growth_enabled': True, 'history_turns': 30,
        })
        assert response.status_code == 200
        payload = response.json()
        effects = payload['_effects']
        assert set(effects) == set(api.SettingsUpdate.model_fields)
        assert set(effects.values()) == {'live', 'restart', 'unused'}
        assert effects['napcat_qq'] == effects['napcat_enabled'] == effects['growth_enabled'] == 'restart'
        assert effects['weixin_enabled'] == 'unused'
        assert effects['history_turns'] == 'live'
        assert payload['napcat_enabled'] is False
        assert (await client.get('/api/settings')).json() == payload

    assert settings.history_turns == 30
    assert settings.napcat_enabled is True
    assert 'BOTHEART_NAPCAT_ENABLED=false\n' in target.read_text(encoding='utf-8')
    assert napcat.read_text(encoding='utf-8') == '# keep this\nNAPCAT_UID=1000\n\nNAPCAT_QQ=\n'


@pytest.mark.parametrize('patch, status', [
    ({'llm_chat_model': 'replacement', 'napcat_qq': 'not numeric'}, 422),
    ({'llm_api_key': 'line\nbreak', 'napcat_qq': '123456'}, 400),
    ({'admin_token': '    ', 'napcat_qq': '123456'}, 422),
])
async def test_settings_validate_the_full_patch_before_writing_either_file(tmp_path, monkeypatch, patch, status):
    target = tmp_path / 'main.env'
    napcat = tmp_path / 'napcat.env'
    target.write_text('BOTHEART_LLM_CHAT_MODEL=original\n', encoding='utf-8')
    napcat.write_text('NAPCAT_QQ=12345\n', encoding='utf-8')
    monkeypatch.setattr(api, 'ENV_PATH', target)
    monkeypatch.setattr(api, 'NAPCAT_ENV_PATH', napcat)
    settings = Settings(admin_token='fixture-admin-access', llm_chat_model='original', _env_file=None)
    app = create_web_app(WebDeps(db=None, llm=SimpleNamespace(), settings=settings))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                           headers={'Authorization': 'Bearer fixture-admin-access'}) as client:
        assert (await client.put('/api/settings', json=patch)).status_code == status
    assert settings.llm_chat_model == 'original'
    assert settings.admin_token == 'fixture-admin-access'
    assert target.read_text(encoding='utf-8') == 'BOTHEART_LLM_CHAT_MODEL=original\n'
    assert napcat.read_text(encoding='utf-8') == 'NAPCAT_QQ=12345\n'


async def test_settings_writes_wait_for_previous_hooks(tmp_path, monkeypatch):
    target = tmp_path / '.env'
    monkeypatch.setattr(api, 'ENV_PATH', target)
    monkeypatch.setattr(api, 'NAPCAT_ENV_PATH', tmp_path / 'napcat.env')
    started, finish = asyncio.Event(), asyncio.Event()

    async def reconcile(_bindings):
        started.set()
        await finish.wait()

    settings = Settings(admin_token='fixture-admin-access', _env_file=None)
    app = create_web_app(WebDeps(db=None, llm=SimpleNamespace(), settings=settings,
                                 identity=SimpleNamespace(reconcile_owners=reconcile)))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                           headers={'Authorization': 'Bearer fixture-admin-access'}) as client:
        first = asyncio.create_task(client.put('/api/settings', json={'owner_binding': 'qq:123'}))
        await asyncio.wait_for(started.wait(), timeout=1)
        second = asyncio.create_task(client.put('/api/settings', json={'history_turns': 30}))
        try:
            done, _ = await asyncio.wait({second}, timeout=0.05)
            assert not done
        finally:
            finish.set()
            results = await asyncio.gather(first, second)
    assert all(response.status_code == 200 for response in results)
    assert target.read_text(encoding='utf-8').splitlines() == [
        'BOTHEART_OWNER_BINDING=qq:123', 'BOTHEART_HISTORY_TURNS=30',
    ]


async def test_root_write_failure_restores_napcat_file_before_applying_runtime_settings(tmp_path, monkeypatch):
    target = tmp_path / '.env'
    napcat = tmp_path / 'napcat.env'
    original = b'# compose settings\r\nNAPCAT_QQ=12345\r\n'
    napcat.write_bytes(original)
    monkeypatch.setattr(api, 'ENV_PATH', target)
    monkeypatch.setattr(api, 'NAPCAT_ENV_PATH', napcat)
    write = api._env_write

    def fail_root_env(path, values):
        if path == target:
            raise OSError('fixture persist failure')
        write(path, values)

    monkeypatch.setattr(api, '_env_write', fail_root_env)
    settings = Settings(admin_token='fixture-admin-access', history_turns=20, _env_file=None)
    app = create_web_app(WebDeps(db=None, llm=SimpleNamespace(), settings=settings))
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url='http://test',
                           headers={'Authorization': 'Bearer fixture-admin-access'}) as client:
        response = await client.put('/api/settings', json={'napcat_qq': '54321', 'history_turns': 30})
    assert response.status_code == 500
    assert settings.history_turns == 20
    assert napcat.read_bytes() == original
    assert not target.exists()


async def test_initiator_is_woken_after_live_settings_are_applied(tmp_path, monkeypatch):
    monkeypatch.setattr(api, 'ENV_PATH', tmp_path / '.env')
    monkeypatch.setattr(api, 'NAPCAT_ENV_PATH', tmp_path / 'napcat.env')
    settings = Settings(admin_token='fixture-admin-access', initiator_enabled=False, _env_file=None)
    observed = []
    app = create_web_app(WebDeps(db=None, llm=SimpleNamespace(), settings=settings, initiator=SimpleNamespace(
        kick=lambda: observed.append(settings.initiator_enabled),
    )))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                           headers={'Authorization': 'Bearer fixture-admin-access'}) as client:
        assert (await client.put('/api/settings', json={'initiator_enabled': True})).status_code == 200
    assert observed == [True]
