import base64
from io import BytesIO

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from botheart.config import settings
from botheart.core.db import DB
from botheart.douyin_recovery import recovery_view
from botheart.douyin_recovery_chrome import (
    AiohttpCDPClient,
    ChromeDouyinBrowser,
    validate_loopback_cdp_url,
)
from botheart.douyin_recovery_relay import build_configured_app, create_app, prepare_unix_socket
from botheart.douyin_recovery_session import RecoverySession
from botheart.identity.companion import CompanionDevices
from botheart.web import companion
from test_companion import companion_client, owner_headers


def _make_png_b64(size=(160, 160), mode='RGB') -> str:
    buf = BytesIO()
    Image.new(mode, size, color=255 if mode == 'L' else (255, 255, 255)).save(buf, format='PNG')
    return base64.b64encode(buf.getvalue()).decode('ascii')


class FakeCDPClient:
    def __init__(self):
        self.targets = [{
            'type': 'page',
            'url': 'https://www.douyin.com/chat?isPopup=1',
            'webSocketDebuggerUrl': 'ws://127.0.0.1:9222/devtools/page/1',
        }]
        self.probe = {'status': 'login_required', 'accounts': []}
        self.qr_ready = True
        self.switch_supported = True
        self.dismiss_result = 'switched'
        self.png_b64 = _make_png_b64()
        self.reloads = 0
        self.screenshots = 0
        self.fail_network = False

    async def list_targets(self):
        if self.fail_network:
            raise OSError('connection refused')
        return list(self.targets)

    async def evaluate(self, ws_url: str, expression: str):
        if self.fail_network:
            raise OSError('connection lost')
        if "status: 'authenticated'" in expression:
            return dict(self.probe)
        if 'clicked: true' in expression:
            if self.qr_ready:
                return {'found': True, 'clicked': False, 'clip': {'x': 10, 'y': 20, 'width': 180, 'height': 180, 'scale': 1}}
            if self.switch_supported:
                self.qr_ready = True
                return {'found': False, 'clicked': True, 'clip': None}
            return {'found': False, 'clicked': False, 'clip': None}
        if 'candidates.find(item => item.hint)' in expression:
            return {'x': 10, 'y': 20, 'width': 180, 'height': 180, 'scale': 1} if self.qr_ready else None
        if 'smsSwitch' in expression:
            return self.dismiss_result
        raise AssertionError('Unexpected CDP expression')

    async def capture_screenshot(self, ws_url: str, clip: dict) -> str:
        self.screenshots += 1
        return self.png_b64

    async def reload(self, ws_url: str) -> None:
        self.reloads += 1


@pytest.mark.parametrize('bad_url', [
    'https://127.0.0.1:9222',
    'http://192.0.2.10:9222',
    'http://example.com:9222',
    'http://127.0.0.1',
    'http://127.0.0.1:9222/json',
    'http://0.0.0.0:9222',
])
def test_cdp_url_rejects_non_loopback_or_malformed_values(bad_url):
    with pytest.raises(ValueError):
        validate_loopback_cdp_url(bad_url)


def test_cdp_url_accepts_loopback_origins():
    assert validate_loopback_cdp_url('http://127.0.0.1:9222/') == 'http://127.0.0.1:9222'
    assert validate_loopback_cdp_url('http://localhost:9222') == 'http://localhost:9222'


def test_browser_requires_expected_account():
    with pytest.raises(ValueError):
        ChromeDouyinBrowser(FakeCDPClient(), expected_account='   ')


async def test_inspect_states_and_account_verification():
    cdp = FakeCDPClient()
    browser = ChromeDouyinBrowser(cdp, expected_account='sec_owner_123', qr_wait_seconds=0)

    assert await browser.inspect() == 'login_required'

    cdp.fail_network = True
    assert await browser.inspect() == 'unavailable'
    cdp.fail_network = False

    # Ambiguous duplicate chat tabs fail closed.
    cdp.targets.append(dict(cdp.targets[0], webSocketDebuggerUrl='ws://127.0.0.1:9222/devtools/page/2'))
    assert await browser.inspect() == 'unavailable'
    cdp.targets.pop()

    # Authenticated without readable account identity fails closed.
    cdp.probe = {'status': 'authenticated', 'accounts': []}
    assert await browser.inspect() == 'unavailable'

    # Authenticated with a different account returns account_mismatch.
    cdp.probe = {'status': 'authenticated', 'accounts': ['sec_stranger_999']}
    assert await browser.inspect() == 'account_mismatch'

    # Authenticated with expected account returns ready.
    cdp.probe = {'status': 'authenticated', 'accounts': ['sec_owner_123']}
    assert await browser.inspect() == 'ready'


async def test_open_and_close_qr_never_disrupt_authenticated_session():
    cdp = FakeCDPClient()
    cdp.qr_ready = False
    browser = ChromeDouyinBrowser(cdp, expected_account='sec_owner_123', qr_wait_seconds=0)

    qr_b64 = await browser.open_qr()
    assert recovery_view({'state': 'qr', 'image': qr_b64, 'expires_at': 160}, 'start', now=100)['state'] == 'qr'
    assert cdp.screenshots == 1

    # Once login succeeds, close_qr must NOT reload or interfere with the live session.
    cdp.probe = {'status': 'authenticated', 'accounts': ['sec_owner_123']}
    await browser.close_qr()
    assert cdp.reloads == 0

    # If still on login page and no SMS switch exists, close_qr reloads to invalidate stale QR.
    cdp.probe = {'status': 'login_required', 'accounts': []}
    cdp.dismiss_result = 'none'
    await browser.open_qr()
    await browser.close_qr()
    assert cdp.reloads == 1


async def test_open_qr_refuses_when_not_login_required():
    cdp = FakeCDPClient()
    cdp.probe = {'status': 'authenticated', 'accounts': ['sec_owner_123']}
    browser = ChromeDouyinBrowser(cdp, expected_account='sec_owner_123', qr_wait_seconds=0)
    with pytest.raises(RuntimeError):
        await browser.open_qr()
    assert cdp.screenshots == 0


async def test_aiohttp_cdp_client_roundtrip_over_local_http_and_ws():
    sample_png = _make_png_b64((120, 120))
    reloaded = []

    async def list_handler(request):
        ws_url = f'ws://127.0.0.1:{request.url.port}/devtools/page/target1'
        return web.json_response([{
            'type': 'page',
            'url': 'https://www.douyin.com/chat',
            'webSocketDebuggerUrl': ws_url,
        }])

    async def ws_handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            req = msg.json()
            method = req['method']
            if method == 'Runtime.evaluate':
                expr = req['params']['expression']
                if "status: 'authenticated'" in expr:
                    val = {'status': 'login_required', 'accounts': []}
                elif 'clicked: true' in expr:
                    val = {'found': True, 'clicked': False, 'clip': {'x': 0, 'y': 0, 'width': 120, 'height': 120, 'scale': 1}}
                else:
                    val = 'switched'
                await ws.send_json({'id': req['id'], 'result': {'result': {'value': val}}})
            elif method == 'Page.captureScreenshot':
                await ws.send_json({'id': req['id'], 'result': {'data': sample_png}})
            elif method == 'Page.reload':
                reloaded.append(True)
                await ws.send_json({'id': req['id'], 'result': {}})
        return ws

    app = web.Application()
    app.router.add_get('/json/list', list_handler)
    app.router.add_get('/devtools/page/target1', ws_handler)
    async with TestServer(app) as server:
        cdp = AiohttpCDPClient(f'http://127.0.0.1:{server.port}')
        browser = ChromeDouyinBrowser(cdp, expected_account='owner_uid', qr_wait_seconds=0)
        assert await browser.inspect() == 'login_required'
        qr = await browser.open_qr()
        assert qr.startswith('iVBORw0KGgo')
        await browser.close_qr()
        with pytest.raises(ValueError):
            await cdp.evaluate('ws://evil.example:9222/devtools/page/1', '1+1')


async def test_end_to_end_companion_to_relay_to_chrome_adapter(tmp_path, monkeypatch):
    cdp = FakeCDPClient()
    browser = ChromeDouyinBrowser(cdp, expected_account='sec_owner_123', qr_wait_seconds=0)
    relay_token = 'r' * 40
    relay_app = create_app(relay_token, RecoverySession(browser, lifetime=60))

    db = DB(tmp_path / 'e2e.db')
    await db.init()
    monkeypatch.setattr(settings, 'douyin_recovery_owner_channel', 'qqbot:private:owner')
    monkeypatch.setattr(settings, 'douyin_recovery_token', relay_token)
    monkeypatch.setattr(settings, 'douyin_recovery_socket', '/tmp/unused-in-test.sock')

    async with TestClient(TestServer(relay_app)) as relay_client:
        async def forward_to_relay(socket_path, token, op, device_scope):
            async with relay_client.post(
                '/douyin/recovery',
                json={'op': op, 'device': device_scope},
                headers={'Authorization': f'Bearer {token}', 'Accept-Encoding': 'identity'},
            ) as resp:
                assert resp.status == 200
                return recovery_view(await resp.json(), op, now=__import__('time').time())

        monkeypatch.setattr(companion, 'request_recovery', forward_to_relay)
        try:
            owner1 = await owner_headers(db, 'owner')
            devices = CompanionDevices(db)
            owner2 = {'Authorization': 'Bearer ' + await devices.redeem(await devices.issue('qqbot', 'owner'))}
            async with companion_client(db, None) as client:
                assert (await client.get('/companion/v1/douyin/recovery', headers=owner1)).json() == {'state': 'login_required'}
                started = (await client.post('/companion/v1/douyin/recovery/start', headers=owner1)).json()
                assert started['state'] == 'qr'
                assert started['image'].startswith('iVBORw0KGgo')
                # Another device from same owner cannot hijack active challenge.
                assert (await client.post('/companion/v1/douyin/recovery/poll', headers=owner2)).json() == {'state': 'checking'}
                # Wrong account clears challenge and surfaces account_mismatch.
                cdp.probe = {'status': 'authenticated', 'accounts': ['wrong_user']}
                assert (await client.post('/companion/v1/douyin/recovery/poll', headers=owner1)).json() == {'state': 'account_mismatch'}
                # Restoring expected account reports ready.
                cdp.probe = {'status': 'authenticated', 'accounts': ['sec_owner_123']}
                assert (await client.post('/companion/v1/douyin/recovery/poll', headers=owner1)).json() == {'state': 'ready'}
        finally:
            await db.close()


def test_prepare_unix_socket_guards_paths(tmp_path):
    with pytest.raises(ValueError):
        prepare_unix_socket('relative.sock')
    regular = tmp_path / 'not_a_socket.txt'
    regular.write_text('keep', encoding='utf-8')
    with pytest.raises(ValueError):
        prepare_unix_socket(regular)
    assert regular.read_text(encoding='utf-8') == 'keep'


def test_build_configured_app_validates_env():
    app = build_configured_app({
        'BOTHEART_DOUYIN_RECOVERY_TOKEN': 't' * 40,
        'BOTHEART_DOUYIN_CHROME_CDP': 'http://127.0.0.1:9222',
        'BOTHEART_DOUYIN_EXPECTED_ACCOUNT': 'sec_owner_123',
        'BOTHEART_DOUYIN_RECOVERY_LIFETIME': '60',
    })
    assert isinstance(app, web.Application)
    with pytest.raises(ValueError):
        build_configured_app({
            'BOTHEART_DOUYIN_RECOVERY_TOKEN': 'short',
            'BOTHEART_DOUYIN_EXPECTED_ACCOUNT': 'sec_owner_123',
        })
