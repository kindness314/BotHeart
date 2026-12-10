import asyncio
from base64 import b64encode
from io import BytesIO

from PIL import Image

from botheart.douyin_recovery_session import RecoverySession


class BrowserFixture:
    state = 'login_required'
    opened = 0
    closed = 0

    async def inspect(self):
        return self.state

    async def open_qr(self):
        self.opened += 1
        with BytesIO() as output:
            Image.new('L', (8, 8)).save(output, format='PNG')
            return b64encode(output.getvalue()).decode('ascii')

    async def close_qr(self):
        self.closed += 1


async def test_only_initiating_device_can_poll_or_cancel():
    browser = BrowserFixture()
    session = RecoverySession(browser)
    assert await session.run('status', 'a') == {'state': 'login_required'}
    results = await asyncio.gather(session.run('start', 'a'), session.run('start', 'b'))
    assert results[0]['state'] == 'qr'
    assert results[1] == {'state': 'checking'}
    assert browser.opened == 1
    assert await session.run('poll', 'b') == {'state': 'checking'}
    assert await session.run('cancel', 'b') == {'state': 'checking'}
    assert await session.run('poll', 'a') == results[0]
    assert await session.run('cancel', 'a') == {'state': 'login_required'}
    assert await session.run('poll', 'a') == {'state': 'expired'}
    assert browser.closed == 1


async def test_expiry_uses_monotonic_clock_and_clears_challenge():
    browser = BrowserFixture()
    clocks = [100, 1000]
    session = RecoverySession(browser, monotonic=lambda: clocks[0], wall=lambda: clocks[1])
    assert (await session.run('start', 'a'))['expires_at'] == 1060
    clocks[:] = [160, 999]
    assert await session.run('poll', 'a') == {'state': 'expired'}
    assert browser.closed == 1


async def test_unknown_never_starts_and_wrong_account_clears_existing_qr():
    browser = BrowserFixture()
    session = RecoverySession(browser)
    browser.state = 'unavailable'
    assert await session.run('start', 'a') == {'state': 'unavailable'}
    assert browser.opened == 0
    browser.state = 'login_required'
    assert (await session.run('start', 'a'))['state'] == 'qr'
    browser.state = 'account_mismatch'
    assert await session.run('poll', 'a') == {'state': 'account_mismatch'}
    assert browser.closed == 1


async def test_verified_recovery_hides_qr_and_does_not_open_another():
    browser = BrowserFixture()
    session = RecoverySession(browser)
    assert (await session.run('start', 'a'))['state'] == 'qr'
    browser.state = 'ready'
    assert await session.run('poll', 'a') == {'state': 'ready'}
    assert await session.run('start', 'a') == {'state': 'ready'}
    assert browser.opened == browser.closed == 1


async def test_abandoned_qr_is_closed_without_another_request():
    closed = asyncio.Event()

    class Browser(BrowserFixture):
        async def close_qr(self):
            await super().close_qr()
            closed.set()

    browser = Browser()
    session = RecoverySession(browser, lifetime=1)
    try:
        assert (await session.run('start', 'a'))['state'] == 'qr'
        await asyncio.wait_for(closed.wait(), timeout=3)
        assert await session.run('poll', 'a') == {'state': 'expired'}
        assert browser.closed == 1
    finally:
        await session.shutdown()
