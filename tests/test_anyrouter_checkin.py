import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from botheart.anyrouter_checkin import (
    inspect_cdp_login_state,
    load_state,
    remote_cdp_password_login,
    run_cdp_checkin,
    run_firefox_checkin,
    run_http_checkin,
    validate_site_origin,
)


class FakeAnyRouterCDP:
    def __init__(self, *, url='https://anyrouter.top/console', response=None, fail=False):
        self.targets = [{
            'type': 'page',
            'url': url,
            'webSocketDebuggerUrl': 'ws://127.0.0.1:9223/devtools/page/ar1',
        }]
        self.response = response
        self.fail = fail
        self.calls = 0

    async def list_targets(self):
        if self.fail:
            raise OSError('chrome not running')
        return list(self.targets)

    async def evaluate_async(self, ws_url: str, expression: str):
        self.calls += 1
        return self.response


@pytest.mark.parametrize('bad', [
    'http://anyrouter.top',
    'https://anyrouter.top/console',
    'https://anyrouter.top?x=1',
    'file:///etc/passwd',
])
def test_validate_site_origin_rejects_unsafe_urls(bad):
    with pytest.raises(ValueError):
        validate_site_origin(bad)


async def test_cdp_checkin_succeeds_and_is_idempotent_same_day(tmp_path):
    state_file = tmp_path / 'last_checkin.json'
    cdp = FakeAnyRouterCDP(response={
        'kind': 'result',
        'user': {'quota': 12_500_000},
        'signResp': {'status': 200, 'contentType': 'application/json', 'json': {'success': True, 'message': '签到成功 +$2.00'}, 'body': ''},
    })
    now = 1_796_880_000.0  # Fixed UTC timestamp

    first = await run_cdp_checkin(cdp, state_file=state_file, now=now)
    assert first['status'] == 'checked_in'
    assert '$25.00' in first['quota_text']
    assert cdp.calls == 1
    assert load_state(state_file) == first

    # Second run on the same calendar day reuses persisted record without hitting browser again.
    second = await run_cdp_checkin(cdp, state_file=state_file, now=now + 3600)
    assert second == first
    assert cdp.calls == 1

    # Next calendar day executes again.
    cdp.response = {
        'kind': 'result',
        'user': {'quota': 13_500_000},
        'signResp': {'status': 200, 'contentType': 'application/json', 'json': {'success': False, 'message': '今日已签到'}, 'body': ''},
    }
    next_day = await run_cdp_checkin(cdp, state_file=state_file, now=now + 86400)
    assert next_day['status'] == 'already_checked_in'
    assert cdp.calls == 2


async def test_cdp_checkin_reports_login_required_and_challenge_without_bypass(tmp_path):
    state_file = tmp_path / 'state.json'
    cdp = FakeAnyRouterCDP(response={
        'kind': 'self_failed',
        'selfResp': {'status': 401, 'contentType': 'application/json', 'json': {'success': False, 'message': '未登录'}, 'body': ''},
    })
    res = await run_cdp_checkin(cdp, state_file=state_file)
    assert res['status'] == 'login_required'

    cdp.response = {'kind': 'challenge', 'httpStatus': 200, 'contentType': 'text/html', 'body': 'verify you are human'}
    res2 = await run_cdp_checkin(cdp, state_file=state_file)
    assert res2['status'] == 'challenge_required'

    cdp.fail = True
    res3 = await run_cdp_checkin(cdp, state_file=state_file)
    assert res3['status'] == 'unavailable'


async def test_http_checkin_rotates_session_cookie_and_detects_waf_html(tmp_path):
    cred = tmp_path / 'session.json'
    cred.write_text(json.dumps({'session': 'old_sess_1', 'api_user': '12345'}), encoding='utf-8')
    state_file = tmp_path / 'http_state.json'
    sign_calls = 0

    async def self_handler(request):
        assert request.headers['New-Api-User'] == '12345'
        assert request.headers['Cookie'] in ('session=old_sess_1', 'session=new_sess_2')
        resp = web.json_response({'success': True, 'data': {'id': 12345, 'quota': 5_000_000}})
        resp.set_cookie('session', 'new_sess_2')
        return resp

    async def sign_handler(request):
        nonlocal sign_calls
        sign_calls += 1
        assert request.headers['Cookie'] == 'session=new_sess_2'
        return web.json_response({'success': True, 'message': '签到成功'})

    app = web.Application()
    app.router.add_get('/api/user/self', self_handler)
    app.router.add_post('/api/user/sign_in', sign_handler)

    async with TestServer(app) as server:
        # Patch only URL validator for localhost TestServer in unit test.
        from botheart import anyrouter_checkin as mod
        orig = mod.validate_site_origin
        mod.validate_site_origin = lambda s: s.rstrip('/')
        try:
            result = await run_http_checkin(
                cred,
                site=f'http://127.0.0.1:{server.port}',
                state_file=state_file,
                session_factory=lambda: aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar()),
            )
        finally:
            mod.validate_site_origin = orig

    assert result['status'] == 'checked_in'
    assert '$10.00' in result['quota_text']
    assert sign_calls == 1
    # Rotated session cookie was persisted back to the credential file.
    saved_cred = json.loads(cred.read_text(encoding='utf-8'))
    assert saved_cred['session'] == 'new_sess_2'


async def test_http_checkin_reports_waf_challenge_cleanly(tmp_path):
    cred = tmp_path / 'session.json'
    cred.write_text(json.dumps({'session': 'sess_1', 'api_user': '12345'}), encoding='utf-8')

    async def waf_handler(request):
        return web.Response(
            status=200,
            content_type='text/html',
            text='<html><script>var arg1="x"; document.cookie="acw_sc__v2=...";</script></html>',
        )

    app = web.Application()
    app.router.add_get('/api/user/self', waf_handler)
    async with TestServer(app) as server:
        from botheart import anyrouter_checkin as mod
        orig = mod.validate_site_origin
        mod.validate_site_origin = lambda s: s.rstrip('/')
        try:
            result = await run_http_checkin(
                cred,
                site=f'http://127.0.0.1:{server.port}',
                session_factory=lambda: aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar()),
            )
        finally:
            mod.validate_site_origin = orig

    assert result['status'] == 'challenge_required'


async def test_firefox_bidi_checkin_succeeds_and_is_idempotent(tmp_path):
    prof = tmp_path / 'ff_profile'
    prof.mkdir()
    state_file = tmp_path / 'ff_state.json'
    calls = 0

    async def fake_bidi(profile_dir, dashboard_url, expression):
        nonlocal calls
        calls += 1
        assert profile_dir == prof
        assert dashboard_url == 'https://anyrouter.top/dashboard'
        assert '/api/user/checkin' in expression
        return json.dumps({
            'kind': 'result',
            'user': {'quota': 7_500_000},
            'signResp': {'status': 200, 'contentType': 'application/json', 'json': {'success': True, 'message': '签到成功'}, 'body': ''},
        })

    now = 1_796_880_000.0
    first = await run_firefox_checkin(prof, state_file=state_file, now=now, bidi_executor=fake_bidi)
    assert first['status'] == 'checked_in'
    assert first['mode'] == 'firefox'
    assert '$15.00' in first['quota_text']
    assert calls == 1

    second = await run_firefox_checkin(prof, state_file=state_file, now=now + 600, bidi_executor=fake_bidi)
    assert second == first
    assert calls == 1


async def test_cdp_inspect_and_remote_password_login_states():
    cdp = FakeAnyRouterCDP(response=json.dumps({'kind': 'ready', 'user': {'quota': 10_000_000}}))
    st = await inspect_cdp_login_state(cdp)
    assert st['state'] == 'ready'
    assert '$20.00' in st['quota_text']

    # Successful remote password login
    res = await remote_cdp_password_login(cdp, username='me@example.com', password='secret-password')
    assert res['state'] == 'ready'
    assert 'secret-password' not in json.dumps(res)

    # Wrong credentials
    cdp.response = json.dumps({
        'kind': 'login_failed',
        'loginResp': {'status': 401, 'contentType': 'application/json', 'json': {'success': False, 'message': '用户名或密码错误'}, 'body': ''},
    })
    bad = await remote_cdp_password_login(cdp, username='me@example.com', password='wrong')
    assert bad['state'] == 'invalid_credentials'

    # Challenge detected -> never bypassed
    cdp.response = json.dumps({'kind': 'challenge'})
    chal = await remote_cdp_password_login(cdp, username='me@example.com', password='pw')
    assert chal['state'] == 'challenge_required'


async def test_same_day_success_is_never_clobbered_by_transient_force_failure(tmp_path):
    state_file = tmp_path / 'mono.json'
    cdp = FakeAnyRouterCDP(response=json.dumps({
        'kind': 'result',
        'user': {'quota': 10_000_000},
        'signResp': {'status': 200, 'contentType': 'application/json', 'json': {'success': True, 'message': '签到成功'}, 'body': ''},
    }))
    now = 1_796_880_000.0
    ok = await run_cdp_checkin(cdp, state_file=state_file, now=now)
    assert ok['status'] == 'checked_in'

    # Later forced run hits transient CDP disconnect -> must NOT overwrite today's success on disk!
    cdp.fail = True
    failed = await run_cdp_checkin(cdp, state_file=state_file, force=True, now=now + 600)
    assert failed['status'] == 'unavailable'
    assert load_state(state_file)['status'] == 'checked_in'
