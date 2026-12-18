import hashlib
import hmac
from http.cookies import SimpleCookie
import ipaddress
import secrets
import time
from collections.abc import Callable
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

PANEL_SESSION_COOKIE = "bh_session"
PANEL_SESSION_TTL_S = 30 * 24 * 3600
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# 内存级吊销状态：支持单个会话退出与「退出所有会话」（重启或轮换 admin_token 时也会自然失效）
_REVOKED_SIDS: set[str] = set()
_REVOKED_ALL_BEFORE: int = 0


def issue_panel_session_cookie(admin_token: str, *, ttl_s: int = PANEL_SESSION_TTL_S) -> tuple[str, int]:
    """签发带 sid/iat/exp 的 HMAC 会话 Cookie 值（HttpOnly + SameSite=Strict）。"""
    clean_tok = (admin_token or "").strip()
    if not clean_tok:
        raise ValueError("admin_token 未配置")
    now = max(int(time.time()), _REVOKED_ALL_BEFORE)
    sid = secrets.token_urlsafe(18)
    exp = now + max(60, int(ttl_s))
    payload = f"botheart:panel-session:v1:{sid}:{now}:{exp}".encode("utf-8")
    sig = hmac.new(clean_tok.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"{sid}.{now}.{exp}.{sig}", exp


def parse_panel_session_cookie(raw_cookie_hdr: str) -> tuple[str, int, int, str] | None:
    if not raw_cookie_hdr:
        return None
    jar = SimpleCookie()
    try:
        jar.load(raw_cookie_hdr)
    except Exception:
        return None
    morsel = jar.get(PANEL_SESSION_COOKIE)
    offered = morsel.value if morsel is not None else ""
    parts = offered.split(".")
    if len(parts) != 4:
        return None
    sid, iat_s, exp_s, sig = parts
    if not sid or not sig:
        return None
    try:
        iat = int(iat_s)
        exp = int(exp_s)
    except ValueError:
        return None
    return sid, iat, exp, sig


def revoke_panel_session_sid(sid: str) -> None:
    if sid:
        _REVOKED_SIDS.add(sid)
        if len(_REVOKED_SIDS) > 4096:
            _REVOKED_SIDS.clear()


def revoke_all_panel_sessions() -> None:
    global _REVOKED_ALL_BEFORE
    _REVOKED_ALL_BEFORE = max(int(time.time()) + 1, _REVOKED_ALL_BEFORE + 1)
    _REVOKED_SIDS.clear()


def reset_panel_session_revocations() -> None:
    """仅用于测试环境重置吊销状态。"""
    global _REVOKED_ALL_BEFORE
    _REVOKED_ALL_BEFORE = 0
    _REVOKED_SIDS.clear()


def _same_origin_for_cookie_write(headers: Headers) -> bool:
    """Cookie 鉴权的写请求必须通过严格同源 CSRF 校验（Origin / Sec-Fetch-Site / Referer）。"""
    sfs = (headers.get("sec-fetch-site") or "").strip().lower()
    if sfs and sfs != "same-origin":
        return False
    host = (headers.get("host") or "").strip().lower()
    origin = (headers.get("origin") or "").strip()
    if origin:
        if origin.lower() == "null" or not host:
            return False
        parsed = urlsplit(origin)
        return parsed.scheme in ("http", "https") and (parsed.netloc or "").lower() == host
    if sfs == "same-origin":
        return True
    referer = (headers.get("referer") or "").strip()
    if referer and host:
        parsed = urlsplit(referer)
        return parsed.scheme in ("http", "https") and (parsed.netloc or "").lower() == host
    return False


def panel_session_cookie_authorized(scope: Scope, token: str) -> bool:
    clean_tok = (token or "").strip()
    if not clean_tok:
        return False
    headers = Headers(scope=scope)
    parsed = parse_panel_session_cookie(headers.get("cookie", ""))
    if parsed is None:
        return False
    sid, iat, exp, sig = parsed
    now = int(time.time())
    if exp < now or sid in _REVOKED_SIDS or iat < _REVOKED_ALL_BEFORE:
        return False
    payload = f"botheart:panel-session:v1:{sid}:{iat}:{exp}".encode("utf-8")
    expected = hmac.new(clean_tok.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False
    method = str(scope.get("method") or "GET").upper()
    if method in _WRITE_METHODS and not _same_origin_for_cookie_write(headers):
        return False
    return True


def panel_authorized(scope: Scope, token: str) -> bool:
    clean_tok = (token or '').strip()
    if clean_tok:
        supplied = Headers(scope=scope).get('authorization', '')
        if supplied and hmac.compare_digest(supplied.encode(), f'Bearer {clean_tok}'.encode()):
            return True
        return panel_session_cookie_authorized(scope, clean_tok)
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
        if path.startswith('/companion/v1/device-actions/') and path.endswith('/result'):
            # 允许 ui_inspect 按需回传压缩 Set-of-Mark 标注图（上限 512 KiB，路由层仍强校验鉴权与归属）
            limit = 512 * 1024
        elif path.startswith('/companion/v1/'):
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
