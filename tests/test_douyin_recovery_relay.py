from aiohttp.test_utils import TestClient, TestServer

from botheart.douyin_recovery_relay import create_app
from botheart.douyin_recovery_session import RecoverySession
from test_douyin_recovery_session import BrowserFixture


async def test_only_authenticated_fixed_operations_reach_browser():
    browser = BrowserFixture()
    path = '/douyin/recovery'
    headers = {'Authorization': 'Bearer ' + 's' * 32}
    payload = {'op': 'start', 'device': 'a' * 64}
    async with TestClient(TestServer(create_app('s' * 32, RecoverySession(browser)))) as client:
        assert (await client.post(path, json=payload)).status == 401
        assert (await client.post(path, json={**payload, 'op': 'send'}, headers=headers)).status == 400
        assert (await client.post(path, json={**payload, 'url': 'https://example.org'}, headers=headers)).status == 400
        assert (await client.post(path + '?op=start', json=payload, headers=headers)).status == 400
        assert browser.opened == 0
        async with client.post(path, json=payload, headers=headers) as response:
            assert response.status == 200
            assert response.headers['Cache-Control'] == 'no-store'
            assert (await response.json())['state'] == 'qr'
        async with client.post(path, json={'op': 'poll', 'device': 'b' * 64}, headers=headers) as response:
            assert await response.json() == {'state': 'checking'}
    assert browser.closed == 1
