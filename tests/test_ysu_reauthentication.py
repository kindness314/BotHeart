import json
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from botheart.ysu.relay import create_app
from botheart.ysu.worker import CAS_LOGIN_REQUIRED


async def test_only_a_normal_query_with_confirmed_cas_loss_starts_a_challenge():
    token = 'a' * 32
    headers = {'Authorization': 'Bearer ' + token}
    execute = AsyncMock(return_value=CAS_LOGIN_REQUIRED)
    login = AsyncMock()
    login.is_frozen = lambda: False
    login.status.return_value = {'state': 'mfa', 'id': 'challenge'}
    async with TestClient(TestServer(create_app(token, execute, login=login))) as client:
        async with client.post('/query', data='exam-snapshot') as response:
            assert response.status == 401
        async with client.post('/query', data='lecture-snapshot', headers=headers) as response:
            assert response.status == 200
        login.on_cas_rejected.assert_not_awaited()
        execute.return_value = '网络错误'
        async with client.post('/query', data='exam-snapshot', headers=headers) as response:
            assert await response.text() == '网络错误'
        login.on_cas_rejected.assert_not_awaited()
        execute.return_value = CAS_LOGIN_REQUIRED
        async with client.post('/query', data='exam-snapshot', headers=headers) as response:
            assert await response.text() == CAS_LOGIN_REQUIRED
        login.on_cas_rejected.assert_awaited_once()
        async with client.get('/login', headers=headers) as response:
            assert await response.json() == {'state': 'mfa', 'id': 'challenge'}
        body = json.dumps({'id': '123456789012345678901234567890ab', 'code': '123456'})
        async with client.post('/login', data=body) as response:
            assert response.status == 401
        login.submit.assert_not_awaited()
        login.submit.return_value = {'state': 'ready'}
        async with client.post('/login', data=body, headers=headers) as response:
            assert response.status == 415
        async with client.post('/login', data=body, headers={**headers, 'Content-Type': 'application/json'}) as response:
            assert await response.json() == {'state': 'ready'}
        login.submit.assert_awaited_once_with('123456789012345678901234567890ab', '123456')


async def test_cas_rejection_pauses_snapshots_until_credentials_change(tmp_path):
    credential = tmp_path / 'cas.json'
    credential.write_text('old')
    execute = AsyncMock(side_effect=['temporary network failure', CAS_LOGIN_REQUIRED,
                                     CAS_LOGIN_REQUIRED, '{"exams": []}'])
    token = 'a' * 32
    headers = {'Authorization': 'Bearer ' + token}

    async def query(client, operation):
        async with client.post('/query', data=operation, headers=headers) as response:
            assert response.status == 200
            return await response.text()

    app = create_app(token, execute, credential_file=credential)
    async with TestClient(TestServer(app)) as client:
        assert await query(client, 'agenda-snapshot') == 'temporary network failure'
        assert await query(client, 'lecture-snapshot') == CAS_LOGIN_REQUIRED
        assert await query(client, 'agenda-snapshot') == CAS_LOGIN_REQUIRED
        assert await query(client, 'exam-snapshot') == CAS_LOGIN_REQUIRED
        assert execute.await_count == 3

    app = create_app(token, execute, credential_file=credential)
    async with TestClient(TestServer(app)) as client:
        assert await query(client, 'lecture-snapshot') == CAS_LOGIN_REQUIRED
        assert execute.await_count == 3
        credential.write_text('fresh credential')
        assert await query(client, 'agenda-snapshot') == '{"exams": []}'
        assert execute.await_count == 4


async def test_mobile_authentication_requires_configured_owner(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from botheart.config import settings
    from botheart.core.db import DB
    from botheart.identity.companion import CompanionDevices
    from botheart.web import companion

    db = DB(tmp_path / 'owner.db')
    await db.init()
    try:
        devices = CompanionDevices(db)
        headers = {}
        for account in ('owner', 'other'):
            await db.execute('INSERT INTO persons(id,name) VALUES(?,?)', (account, account))
            await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot',?,?,1)",
                             (account, account))
            headers[account] = {'Authorization': 'Bearer ' + await devices.redeem(await devices.issue('qqbot', account))}
        monkeypatch.setattr(settings, 'ysu_owner_channel', 'qqbot:private:owner')
        relay = AsyncMock(return_value={'state': 'ready'})
        monkeypatch.setattr(companion, 'login_remote', relay)
        app = FastAPI()
        app.include_router(companion.companion_router(db, None))
        body = {'id': 'a' * 32, 'code': '987654'}
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://test.invalid') as client:
            path = '/companion/v1/ysu/login'
            assert (await client.post(path, json=body)).status_code == 401
            assert (await client.post(path, json=body, headers=headers['other'])).status_code == 403
            bad = await client.post(path, json={**body, 'code': 'too long and invalid'}, headers=headers['owner'])
            assert bad.status_code == 400 and 'too long' not in bad.text
            relay.assert_not_awaited()
            result = await client.post(path, json=body, headers=headers['owner'])
            assert result.status_code == 200 and result.json() == {'state': 'ready'}
            start = {'action': 'start'}
            assert (await client.post(path, json=start, headers=headers['other'])).status_code == 403
            assert (await client.post(path, json=start, headers=headers['owner'])).status_code == 200
            assert relay.await_args.args[-1] == start
            assert result.headers['Cache-Control'] == 'no-store'
            assert relay.await_args_list[-2].args[-1] == body
            assert (await db.query_one('SELECT count(*) AS n FROM messages'))['n'] == 0
    finally:
        await db.close()


async def test_frozen_login_page_stops_queries_and_authentication_after_restart(tmp_path, monkeypatch):
    import sys
    from types import ModuleType

    from requests import Response

    from botheart.ysu import reauth
    from botheart.ysu.cas_storage import save_cas_file

    cookie = tmp_path / 'cas.json'
    save_cas_file(cookie, 'old')
    encrypted = tmp_path / 'cas-login.cred'
    encrypted.touch()
    backend = reauth.CASReauthentication(cookie, encrypted)
    monkeypatch.setattr(backend, '_credentials', lambda: ('owner', 'synthetic', 'sms'))
    attempts = []

    class CAS:
        def __init__(self, session, timeout):
            self.session = session

        def fetch_captcha(self, username):
            attempts.append(username)
            response = Response()
            response.status_code = 200
            response.url = 'https://cer.ysu.edu.cn/authserver/login'
            response.encoding = 'utf-8'
            response._content = '<title>统一身份认证 IP被冻结</title>'.encode()
            for hook in self.session.hooks['response']:
                hook(response)
            return None

    module = ModuleType('ysu_sdk.cas')
    module.CASClient = CAS
    monkeypatch.setitem(sys.modules, 'ysu_sdk.cas', module)
    await backend.on_cas_rejected()
    await backend.task
    assert await backend.status() == {'state': 'ip_frozen'}

    backend = reauth.CASReauthentication(cookie, encrypted)
    await backend.on_cas_rejected()
    assert backend.task is None
    execute = AsyncMock(return_value='fresh result')
    headers = {'Authorization': 'Bearer ' + 'a' * 32}
    app = create_app('a' * 32, execute, login=backend, credential_file=cookie)
    async with TestClient(TestServer(app)) as client:
        async with client.get('/login', headers=headers) as response:
            assert await response.json() == {'state': 'ip_frozen'}
        for operation in ('exam-snapshot', 'agenda-snapshot', 'lecture-snapshot'):
            async with client.post('/query', data=operation, headers=headers) as response:
                assert await response.text() == CAS_LOGIN_REQUIRED
        execute.assert_not_awaited()
        assert attempts == ['owner']
        challenge = {'state': 'captcha', 'id': 'b' * 32}
        monkeypatch.setattr(backend, '_start', lambda: challenge)
        async with client.post('/login', json={'action': 'start'}) as response:
            assert response.status == 401
        assert backend.task is None
        async with client.post('/login', json={'action': 'start'}, headers=headers) as response:
            assert await response.json() == {'state': 'processing'}
        await backend.task
        async with client.get('/login', headers=headers) as response:
            assert await response.json() == challenge
        async with client.post('/query', data='agenda-snapshot', headers=headers) as response:
            assert await response.text() == CAS_LOGIN_REQUIRED
        execute.assert_not_awaited()
        async with client.post('/login', json={'action': 'start'}, headers=headers) as response:
            assert await response.json() == challenge

        def complete_challenge(code):
            assert code == 'abcd'
            save_cas_file(cookie, 'new')
            return {'state': 'ready'}
        monkeypatch.setattr(backend, '_password_step', complete_challenge)
        async with client.post('/login', json={'id': challenge['id'], 'code': 'abcd'}, headers=headers) as response:
            assert await response.json() == {'state': 'ready'}
        async with client.post('/query', data='agenda-snapshot', headers=headers) as response:
            assert await response.text() == 'fresh result'


async def test_fedora_challenge_keeps_one_session_and_rejects_a_reused_code(tmp_path, monkeypatch):
    import sys
    from types import ModuleType, SimpleNamespace

    from botheart.ysu import reauth
    from botheart.ysu.cas_storage import save_cas_file

    cookie = tmp_path / 'cas.json'
    save_cas_file(cookie, 'old')
    encrypted = tmp_path / 'cas-login.cred'
    encrypted.touch()
    backend = reauth.CASReauthentication(cookie, encrypted)
    monkeypatch.setattr(backend, '_credentials', lambda: ('owner', 'synthetic', 'sms'))
    mfa_sent = []
    verified = []

    class CAS:
        def __init__(self, session, timeout):
            self.session = session

        def fetch_captcha(self, username):
            return SimpleNamespace(image_png=b'\x89PNG\r\n\x1a\n' + b'synthetic')

        def login_step1(self, username, password, *, captcha):
            assert captcha == 'abcd'
            return SimpleNamespace(authenticated=False, needs_mfa=True)

        def request_mfa_code(self, username, *, method):
            mfa_sent.append(method)
            return 'pending'

        def submit_mfa_code(self, challenge, code):
            verified.append((challenge, code))
            return SimpleNamespace(cookies=[SimpleNamespace(name='CASTGC', domain='cer.ysu.edu.cn', value='new')],
                                   to_json=lambda: 'new')

    module = ModuleType('ysu_sdk.cas')
    module.CASClient = CAS
    monkeypatch.setitem(sys.modules, 'ysu_sdk.cas', module)
    await backend.on_cas_rejected()
    await backend.task
    captcha = await backend.status()
    assert captcha['state'] == 'captcha'
    await backend.on_cas_rejected()
    assert await backend.status() == captcha
    mfa = await backend.submit(captcha['id'], 'abcd')
    assert mfa['state'] == 'mfa' and mfa_sent == ['sms']
    assert (await backend.submit(captcha['id'], 'abcd'))['state'] == 'stale'
    assert await backend.submit(mfa['id'], '123456') == {'state': 'ready'}
    assert (await backend.submit(mfa['id'], '123456'))['state'] == 'stale'
    assert verified == [('pending', '123456')]
    assert cookie.read_text() == 'new'
    await backend.shutdown()
