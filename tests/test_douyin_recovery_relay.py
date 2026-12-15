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


async def test_streak_relay_accepts_confirm_recover_target_and_blocks_extra_fields():
    class _FakeStreak:
        def __init__(self):
            self.calls = []

        async def inspect_status(self):
            self.calls.append(('status', ''))
            return {'status': 'already_renewed', 'message': 'ok'}

        async def confirm_recover(self, *, target_query: str = ''):
            self.calls.append(('confirm_recover', target_query))
            return {'status': 'sent_confirmed', 'confirmed_recover_targets': [target_query or '全部'], 'message': 'ok'}

    browser = BrowserFixture()
    streak = _FakeStreak()
    headers = {'Authorization': 'Bearer ' + 's' * 32}
    async with TestClient(TestServer(create_app('s' * 32, RecoverySession(browser), streak_service=streak))) as client:
        # 非 confirm_recover 不允许带 target 字段
        assert (await client.post('/douyin/streak', json={'op': 'status', 'target': 'x'}, headers=headers)).status == 400
        # confirm_recover 允许带合法 target 并原样透传
        async with client.post('/douyin/streak', json={'op': 'confirm_recover', 'target': '好友乙'}, headers=headers) as resp:
            assert resp.status == 200
            data = await resp.json()
            assert data['status'] == 'sent_confirmed'
            assert data['confirmed_recover_targets'] == ['好友乙']
    assert streak.calls == [('confirm_recover', '好友乙')]

