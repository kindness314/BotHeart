import hashlib
import hmac
from http.cookies import SimpleCookie
import ipaddress
import time
from collections.abc import Callable

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


def panel_authorized(scope: Scope, token: str) -> bool:
    clean_tok = (token or '').strip()
    if clean_tok:
        supplied = Headers(scope=scope).get('authorization', '')
        return hmac.compare_digest(supplied.encode(), f'Bearer {clean_tok}'.encode())
    client = scope.get('client')
    try:
        return client is not None and ipaddress.ip_address(client[0]).is_loopback
    except ValueError:
        return False


def _ext_console_cookie_authorized(scope: Scope, token: str, ext_id: str) -> bool:
    clean_tok = (token or '').strip()
    if not clean_tok or not ext_id:
        return False
    cookie_hdr = Headers(scope=scope).get('cookie', '')
    if not cookie_hdr:
        return False
    jar = SimpleCookie()
    try:
        jar.load(cookie_hdr)
    except Exception:
        return False
    morsel = jar.get('bh_ext_console')
    offered = morsel.value if morsel is not None else ''
    if not offered or '.' not in offered:
        return False
    exp_str, sig = offered.split('.', 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    payload = f'botheart:ext-console:v2:{ext_id}:{exp}'.encode('utf-8')
    expected = hmac.new(clean_tok.encode('utf-8'), payload, hashlib.sha256).hexdigest()
    return bool(sig and hmac.compare_digest(sig, expected))


class BodyLimit:
    """Limit request bodies before validation, including chunked uploads."""

    def __init__(self, app: ASGIApp, admin_token: Callable[[], str]) -> None:
        self.admin_token = admin_token
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http' or scope['method'] not in ('POST', 'PUT', 'PATCH', 'DELETE'):
            await self.app(scope, receive, send)
            return

        path = scope['path']
        if path == '/companion/v1/attachments' and scope['method'] == 'POST':
            # The authenticated upload handler bounds the stream before decoding it.
            await self.app(scope, receive, send)
            return
        if path.startswith('/companion/v1/'):
            limit = 64 * 1024
        elif path.startswith('/api/'):
            if not panel_authorized(scope, self.admin_token()):
                limit = 64 * 1024
            elif path.startswith('/api/qq/chats/'):
                limit = 22 * 1024 * 1024
            elif path.startswith('/api/reading/'):
                limit = 8 * 1024 * 1024
            elif path == '/api/tasks/import':
                limit = 2 * 1024 * 1024
            else:
                limit = 1024 * 1024
        elif path.startswith('/ext-console/'):
            parts = path.split('/', 3)
            ext_id = parts[2] if len(parts) > 2 else ''
            tok = self.admin_token()
            authed = panel_authorized(scope, tok) or _ext_console_cookie_authorized(scope, tok, ext_id)
            limit = 4 * 1024 * 1024 if authed else 64 * 1024
        else:
            await self.app(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            chunk = message.get('body', b'')
            if len(body) + len(chunk) > limit:
                response = JSONResponse({'detail': '请求正文过大。'}, status_code=413)
                await response(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get('more_body', False):
                break

        supplied = False

        async def bounded_receive():
            nonlocal supplied
            if supplied:
                return await receive()
            supplied = True
            return {'type': 'http.request', 'body': bytes(body), 'more_body': False}

        await self.app(scope, bounded_receive, send)
