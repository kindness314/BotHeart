"""Private Unix socket relay and client for Fedora AnyRouter daily check-in and remote relogin."""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp
from aiohttp import web

from botheart.anyrouter_checkin import (
    DEFAULT_SITE,
    VALID_STATUSES,
    LoopbackAnyRouterCDP,
    inspect_cdp_login_state,
    load_state,
    remote_cdp_password_login,
    run_configured,
)
from botheart.douyin_recovery_relay import start_unix_site

_TOKEN_RE = re.compile(r'[A-Za-z0-9_-]{32,128}')
_OPS = ('status', 'run', 'force')
_RECOVERY_STATES = frozenset({
    'ready', 'login_required', 'invalid_credentials', 'challenge_required',
    'checked_in', 'already_checked_in', 'unavailable', 'unconfigured', 'error',
})
_NO_STORE = {'Cache-Control': 'no-store'}
_MAX_REPLY = 16 * 1024


def sanitize_checkin_view(data: Any) -> dict[str, Any]:
    """Validate and bound AnyRouter relay responses to safe fixed fields."""
    if not isinstance(data, dict):
        return {'status': 'unavailable', 'message': 'AnyRouter 中继响应无效'}
    status = data.get('status')
    if status == 'idle':
        return {'status': 'idle', 'message': '尚无签到记录'}
    if not isinstance(status, str) or status not in VALID_STATUSES:
        return {'status': 'unavailable', 'message': 'AnyRouter 中继状态未知'}
    date_str = str(data.get('date') or '')[:16]
    message = str(data.get('message') or '')[:200]
    quota_text = str(data.get('quota_text') or '')[:120]
    mode = str(data.get('mode') or '')[:16]
    site = str(data.get('site') or '')[:120]
    checked_at = data.get('checked_at')
    checked_ts = checked_at if type(checked_at) is int and checked_at >= 0 else 0
    return {
        'date': date_str,
        'status': status,
        'message': message,
        'quota_text': quota_text,
        'checked_at': checked_ts,
        'mode': mode,
        'site': site,
    }


def sanitize_recovery_view(data: Any) -> dict[str, Any]:
    """Allow only bounded non-sensitive AnyRouter recovery states."""
    if not isinstance(data, dict):
        return {'state': 'unavailable', 'message': 'AnyRouter 恢复服务响应无效', 'quota_text': ''}
    state = data.get('state') or data.get('status')
    if not isinstance(state, str) or state not in _RECOVERY_STATES:
        return {'state': 'unavailable', 'message': 'AnyRouter 恢复状态未知', 'quota_text': ''}
    return {
        'state': state,
        'message': str(data.get('message') or '')[:200],
        'quota_text': str(data.get('quota_text') or '')[:120],
    }


def create_app(
    token: str,
    runner: Callable[[bool], Awaitable[dict[str, Any]]],
    state_loader: Callable[[], dict[str, Any] | None],
    *,
    inspector: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    password_login: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    max_login_failures: int = 3,
    login_cooldown_s: float = 60.0,
) -> web.Application:
    if not _TOKEN_RE.fullmatch(token):
        raise ValueError('Configure a dedicated AnyRouter relay token')
    expected = 'Bearer ' + token
    lock = asyncio.Lock()
    login_failures = 0
    cooldown_until = 0.0

    def _require_auth(request: web.Request) -> None:
        offered = request.headers.getall('Authorization', [])
        if len(offered) != 1 or not offered[0].isascii() or not hmac.compare_digest(offered[0], expected):
            raise web.HTTPUnauthorized(headers=_NO_STORE)
        if (request.rel_url.raw_query_string or request.content_type != 'application/json'
                or request.headers.get('Content-Encoding', 'identity') != 'identity'):
            raise web.HTTPBadRequest(headers=_NO_STORE)

    async def handle(request: web.Request) -> web.Response:
        _require_auth(request)
        try:
            payload = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(headers=_NO_STORE) from None
        if not isinstance(payload, dict) or set(payload) != {'op'} or payload['op'] not in _OPS:
            raise web.HTTPBadRequest(headers=_NO_STORE)
        op = payload['op']
        if op == 'status':
            cached = state_loader()
            view = sanitize_checkin_view(cached) if cached is not None else {'status': 'idle', 'message': '尚无签到记录'}
            return web.json_response(view, headers=_NO_STORE)
        async with lock:
            result = await runner(op == 'force')
        return web.json_response(sanitize_checkin_view(result), headers=_NO_STORE)

    async def handle_recovery(request: web.Request) -> web.Response:
        _require_auth(request)
        try:
            payload = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(headers=_NO_STORE) from None
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(headers=_NO_STORE)
        op = payload.get('op')
        if op == 'status' and set(payload) == {'op'}:
            if inspector is None:
                return web.json_response(
                    {'state': 'unconfigured', 'message': '当前模式不支持远程浏览器状态检查', 'quota_text': ''},
                    headers=_NO_STORE,
                )
            async with lock:
                res = await inspector()
            return web.json_response(sanitize_recovery_view(res), headers=_NO_STORE)
        if op == 'checkin' and set(payload) == {'op'}:
            async with lock:
                res = await runner(False)
            return web.json_response(sanitize_recovery_view(res), headers=_NO_STORE)
        if op == 'login' and set(payload) == {'op', 'username', 'password'}:
            username = payload.get('username')
            password = payload.get('password')
            if (not isinstance(username, str) or not isinstance(password, str)
                    or not username.strip() or len(username) > 128 or not password or len(password) > 256):
                raise web.HTTPBadRequest(headers=_NO_STORE)
            if password_login is None:
                return web.json_response(
                    {'state': 'unconfigured', 'message': '当前模式不支持远程密码重登', 'quota_text': ''},
                    headers=_NO_STORE,
                )
            async with lock:
                nonlocal login_failures, cooldown_until
                now_m = monotonic()
                if now_m < cooldown_until:
                    return web.json_response(
                        {'state': 'unavailable', 'message': '登录失败次数过多，请稍后再试', 'quota_text': ''},
                        headers=_NO_STORE,
                    )
                res = await password_login(username, password)
                view = sanitize_recovery_view(res)
                if view['state'] == 'ready':
                    login_failures = 0
                    cooldown_until = 0.0
                elif view['state'] in ('invalid_credentials', 'challenge_required', 'error'):
                    login_failures += 1
                    if login_failures >= max_login_failures:
                        cooldown_until = monotonic() + login_cooldown_s
                        login_failures = 0
            return web.json_response(view, headers=_NO_STORE)
        raise web.HTTPBadRequest(headers=_NO_STORE)

    app = web.Application(client_max_size=1024)
    app.router.add_post('/anyrouter/checkin', handle)
    app.router.add_post('/anyrouter/recovery', handle_recovery)
    return app


async def request_anyrouter(socket_path: str, token: str, op: str = 'status') -> dict[str, Any]:
    if op not in _OPS:
        raise ValueError(f'Unsupported AnyRouter op: {op}')
    if not socket_path or not Path(socket_path).is_absolute() or not _TOKEN_RE.fullmatch(token):
        return {'status': 'unconfigured', 'message': 'AnyRouter 签到中继未配置'}
    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=socket_path),
            timeout=aiohttp.ClientTimeout(total=25),
            trust_env=False,
            auto_decompress=False,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            async with session.post(
                'http://localhost/anyrouter/checkin',
                json={'op': op},
                allow_redirects=False,
                headers={'Authorization': f'Bearer {token}', 'Accept-Encoding': 'identity'},
            ) as response:
                if (response.status == 200 and response.content_type == 'application/json'
                        and response.headers.get('Content-Encoding', 'identity') == 'identity'):
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(4096):
                        if len(body) + len(chunk) > _MAX_REPLY:
                            return {'status': 'unavailable', 'message': 'AnyRouter 中继响应过大'}
                        body.extend(chunk)
                    return sanitize_checkin_view(json.loads(body))
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
        pass
    return {'status': 'unavailable', 'message': '无法连接 Fedora AnyRouter 中继服务'}


async def request_anyrouter_recovery(socket_path: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not socket_path or not Path(socket_path).is_absolute() or not _TOKEN_RE.fullmatch(token):
        return {'state': 'unconfigured', 'message': 'AnyRouter 恢复未配置', 'quota_text': ''}
    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=socket_path),
            timeout=aiohttp.ClientTimeout(total=25),
            trust_env=False,
            auto_decompress=False,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            async with session.post(
                'http://localhost/anyrouter/recovery',
                json=payload,
                allow_redirects=False,
                headers={'Authorization': f'Bearer {token}', 'Accept-Encoding': 'identity'},
            ) as response:
                if (response.status == 200 and response.content_type == 'application/json'
                        and response.headers.get('Content-Encoding', 'identity') == 'identity'):
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(4096):
                        if len(body) + len(chunk) > _MAX_REPLY:
                            return {'state': 'unavailable', 'message': 'AnyRouter 恢复响应过大', 'quota_text': ''}
                        body.extend(chunk)
                    return sanitize_recovery_view(json.loads(body))
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
        pass
    return {'state': 'unavailable', 'message': '无法连接 Fedora AnyRouter 恢复服务', 'quota_text': ''}


def _default_socket_path() -> str:
    runtime = os.environ.get('XDG_RUNTIME_DIR', '').strip()
    if runtime:
        return str(Path(runtime) / 'botheart-anyrouter' / 'checkin.sock')
    return str(Path.home() / '.local' / 'state' / 'botheart-anyrouter' / 'checkin.sock')


def _state_file(env: dict[str, str]) -> Path:
    raw = (env.get('BOTHEART_ANYROUTER_STATE_FILE') or '').strip()
    return Path(raw) if raw else (Path.home() / '.local' / 'state' / 'botheart-anyrouter' / 'last_checkin.json')


def build_configured_app(environ: dict[str, str] | None = None) -> web.Application:
    env = os.environ if environ is None else environ
    token = env.get('BOTHEART_ANYROUTER_RELAY_TOKEN', '')
    state_path = _state_file(env)
    mode = (env.get('BOTHEART_ANYROUTER_MODE') or 'cdp').strip().lower()
    site = (env.get('BOTHEART_ANYROUTER_SITE') or DEFAULT_SITE).strip()
    api_user = (env.get('BOTHEART_ANYROUTER_API_USER') or '').strip()

    async def _run(force: bool) -> dict[str, Any]:
        return await run_configured(force=force, environ=env)

    inspector = None
    password_login = None
    if mode == 'cdp':
        cdp_url = (env.get('BOTHEART_ANYROUTER_CHROME_CDP') or 'http://127.0.0.1:9225').strip()
        cdp = LoopbackAnyRouterCDP(cdp_url)

        async def _inspect() -> dict[str, Any]:
            return await inspect_cdp_login_state(cdp, site=site, api_user=api_user)

        async def _login(username: str, password: str) -> dict[str, Any]:
            return await remote_cdp_password_login(cdp, username=username, password=password, site=site)

        inspector = _inspect
        password_login = _login

    return create_app(token, _run, lambda: load_state(state_path), inspector=inspector, password_login=password_login)


def main() -> None:
    app = build_configured_app()
    loopback_port = os.environ.get('BOTHEART_ANYROUTER_RELAY_LOOPBACK_PORT', '').strip()
    if loopback_port:
        port = int(loopback_port)
        if not (1024 <= port <= 65535):
            raise ValueError('Loopback port must be in 1024..65535')
        web.run_app(app, host='127.0.0.1', port=port, access_log=None, keepalive_timeout=5)
        return
    socket_path = os.environ.get('BOTHEART_ANYROUTER_RELAY_SOCKET', '').strip() or _default_socket_path()

    async def _serve() -> None:
        runner, path = await start_unix_site(app, socket_path)
        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()
            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass

    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
