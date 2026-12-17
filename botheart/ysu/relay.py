"""Fixed read-only YSU query endpoint, reached through a private SSH forward."""
from __future__ import annotations

import hmac
import json
import os
import re
from pathlib import Path

import aiohttp
from aiohttp import web

from botheart.ysu.cas_storage import credential_generation
from botheart.ysu.queries import Query, parse
from botheart.ysu.worker import AGENDA_REPLY_BYTES, CAS_LOGIN_REQUIRED, run_configured

_TOKEN = re.compile(r'[A-Za-z0-9_-]{32,128}')
_REQUEST_LIMIT = 512
_REPLY_LIMIT = 64 * 1024
_UNAVAILABLE = '燕大查询服务暂不可用，请稍后再试。'


_BACKGROUND_SNAPSHOTS = frozenset({'lecture-snapshot', 'agenda-snapshot'})


def create_app(token: str, execute, *, login=None, credential_file: Path | None = None) -> web.Application:
    if not _TOKEN.fullmatch(token):
        raise ValueError('Configure a dedicated YSU relay token.')
    authorization = 'Bearer ' + token
    pause_file = credential_file.with_suffix('.sync-paused') if credential_file is not None else None

    def require_token(request: web.Request) -> None:
        offered = request.headers.getall('Authorization', [])
        if len(offered) != 1 or not offered[0].isascii() or not hmac.compare_digest(offered[0], authorization):
            raise web.HTTPUnauthorized()

    async def query(request: web.Request) -> web.Response:
        require_token(request)
        if not _has_single_content_type(request.headers, 'text/plain') or not _is_identity_encoding(request.headers):
            raise web.HTTPUnsupportedMediaType()
        if request.rel_url.raw_query_string:
            raise web.HTTPBadRequest()
        try:
            args = (await request.read()).decode('utf-8')
            if args == 'lecture-snapshot':
                operation = Query('lecture-snapshot', period='week')
            elif args == 'exam-snapshot':
                operation = Query('exam-snapshot')
            elif args == 'agenda-snapshot':
                operation = Query('agenda-snapshot', period='week')
            else:
                operation = parse(args)
        except (UnicodeError, ValueError):
            raise web.HTTPBadRequest() from None
        if operation.action == 'help':
            raise web.HTTPBadRequest()
        if login is not None and login.is_frozen():
            return web.Response(text=CAS_LOGIN_REQUIRED, headers={'Cache-Control': 'no-store'})
        generation = credential_generation(credential_file) if credential_file is not None else ''
        is_background = operation.action in _BACKGROUND_SNAPSHOTS
        already_paused = False
        if generation and pause_file is not None:
            try:
                already_paused = pause_file.read_text(encoding='ascii') == generation
            except (OSError, UnicodeDecodeError):
                already_paused = False
        if is_background and already_paused:
            return web.Response(text=CAS_LOGIN_REQUIRED, headers={'Cache-Control': 'no-store'})
        result = await execute(operation)
        if result == CAS_LOGIN_REQUIRED:
            current_gen = credential_generation(credential_file) if credential_file is not None else ''
            # 若查询在途期间已完成重新认证（凭据代次已更新），绝不用旧查询失败覆盖新登录态
            if not generation or not current_gen or current_gen == generation:
                if generation and pause_file is not None and not already_paused:
                    from botheart.ysu.cas_storage import save_cas_file
                    save_cas_file(pause_file, generation.encode('ascii'))
                if login is not None and not is_background:
                    await login.on_cas_rejected()
        return web.Response(text=result, headers={'Cache-Control': 'no-store'})

    app = web.Application(client_max_size=_REQUEST_LIMIT + 1)
    app.router.add_post('/query', query)
    if login is not None:
        async def authenticate(request: web.Request) -> web.Response:
            require_token(request)
            if request.rel_url.raw_query_string or not _is_identity_encoding(request.headers):
                raise web.HTTPBadRequest()
            if request.method == 'GET':
                result = await login.status()
            else:
                if not _has_single_content_type(request.headers, 'application/json'):
                    raise web.HTTPUnsupportedMediaType()
                try:
                    data = await request.json()
                    if data == {'action': 'start'}:
                        result = await login.start(manual=True)
                        return web.json_response(result, headers={'Cache-Control': 'no-store'})
                    if data == {'action': 'refresh'}:
                        result = await login.refresh_captcha()
                        return web.json_response(result, headers={'Cache-Control': 'no-store'})
                    challenge_id, code = data['id'], data['code']
                    if not (re.fullmatch(r'[a-f0-9]{32}', challenge_id) and re.fullmatch(r'[A-Za-z0-9]{1,12}', code)):
                        raise ValueError()
                except (TypeError, KeyError, ValueError, UnicodeError, RecursionError, LookupError):
                    raise web.HTTPBadRequest() from None
                result = await login.submit(challenge_id, code)
            return web.json_response(result, headers={'Cache-Control': 'no-store'})

        async def close_login(app):
            await login.shutdown()

        app.router.add_get('/login', authenticate, allow_head=False)
        app.router.add_post('/login', authenticate)
        app.on_cleanup.append(close_login)
    return app


def _is_identity_encoding(headers) -> bool:
    vals = headers.getall('Content-Encoding', [])
    return len(vals) == 0 or (len(vals) == 1 and vals[0].strip().lower() == 'identity')


def _has_single_content_type(headers, expected: str) -> bool:
    vals = headers.getall('Content-Type', [])
    return len(vals) == 1 and vals[0].split(';', 1)[0].strip().lower() == expected


async def query_remote(args: str, socket_path: str, token: str) -> str:
    if not socket_path or not Path(socket_path).is_absolute() or not _TOKEN.fullmatch(token):
        return _UNAVAILABLE
    data = args.encode('utf-8')
    reply_limit = AGENDA_REPLY_BYTES if args == 'agenda-snapshot' else _REPLY_LIMIT
    if len(data) > _REQUEST_LIMIT:
        return '燕大查询参数过长。'
    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=socket_path), timeout=aiohttp.ClientTimeout(total=38),
            trust_env=False, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            async with session.post('http://localhost/query', data=data, allow_redirects=False, headers={
                'Authorization': f'Bearer {token}', 'Content-Type': 'text/plain; charset=utf-8',
                'Accept-Encoding': 'identity',
            }) as response:
                if (response.status != 200 or not _has_single_content_type(response.headers, 'text/plain')
                        or not _is_identity_encoding(response.headers)
                        or response.content_length is not None and response.content_length > reply_limit):
                    return _UNAVAILABLE
                result = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    if len(result) + len(chunk) > reply_limit:
                        return _UNAVAILABLE
                    result.extend(chunk)
                return result.decode('utf-8') or _UNAVAILABLE
    except (aiohttp.ClientError, OSError, ValueError, TimeoutError):
        return _UNAVAILABLE


_LOGIN_STATES = frozenset({
    'idle', 'processing', 'captcha', 'mfa', 'ready', 'failed',
    'expired', 'ip_frozen', 'stale', 'unconfigured', 'unavailable',
})
_LOGIN_METHODS = frozenset({'sms', 'cpdaily'})
_LOGIN_ID = re.compile(r'^[a-f0-9]{32}$')
_PNG_B64 = re.compile(r'^iVBORw0KGgo[A-Za-z0-9+/]*={0,2}$')


def _sanitize_login_view(view: object) -> dict:
    if not isinstance(view, dict):
        return {'state': 'unavailable'}
    state = view.get('state')
    if not isinstance(state, str) or state not in _LOGIN_STATES:
        return {'state': 'unavailable'}
    clean: dict[str, str] = {'state': state}
    if state in {'captcha', 'mfa'}:
        challenge_id = view.get('id')
        if not isinstance(challenge_id, str) or not _LOGIN_ID.fullmatch(challenge_id):
            return {'state': 'unavailable'}
        clean['id'] = challenge_id
    if state == 'captcha':
        image = view.get('image')
        if (not isinstance(image, str) or len(image) > 132 * 1024
                or len(image) % 4 != 0 or not _PNG_B64.fullmatch(image)):
            return {'state': 'unavailable'}
        clean['image'] = image
    elif state == 'mfa':
        method = view.get('method')
        if isinstance(method, str):
            if method not in _LOGIN_METHODS:
                return {'state': 'unavailable'}
            clean['method'] = method
    return clean


async def login_remote(socket_path: str, token: str, submission: dict | None = None) -> dict:
    if not socket_path or not Path(socket_path).is_absolute() or not _TOKEN.fullmatch(token):
        return {'state': 'unconfigured'}
    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=socket_path), timeout=aiohttp.ClientTimeout(total=25),
            trust_env=False, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            method = 'GET' if submission is None else 'POST'
            async with session.request(method, 'http://localhost/login', json=submission, allow_redirects=False,
                                       headers={'Authorization': f'Bearer {token}', 'Accept-Encoding': 'identity'}) as response:
                if response.status == 404:
                    return {'state': 'unconfigured'}
                if (response.status != 200 or not _has_single_content_type(response.headers, 'application/json')
                        or not _is_identity_encoding(response.headers)):
                    return {'state': 'unavailable'}
                body = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    if len(body) + len(chunk) > 140 * 1024:
                        return {'state': 'unavailable'}
                    body.extend(chunk)
                view = json.loads(body)
                return _sanitize_login_view(view)
    except (aiohttp.ClientError, OSError, ValueError, TimeoutError, RecursionError):
        return {'state': 'unavailable'}


def main() -> None:
    token = os.environ.get('BOTHEART_YSU_RELAY_TOKEN', '')
    path = str(Path.home() / '.config/botheart-ysu/cas.json')
    meter = os.environ.get('BOTHEART_YSU_METER_ACCOUNT', '')
    legacy = os.environ.get('BOTHEART_YSU_ALLOW_LEGACY_HTTP', '').lower() == 'true'

    async def execute(query):
        return await run_configured(query, credential_file=path, meter_account=meter, allow_legacy_http=legacy)

    from botheart.ysu.reauth import CASReauthentication

    login = CASReauthentication(Path(path), Path(path).with_name('cas-login.cred'))
    app = create_app(token, execute, login=login, credential_file=Path(path))
    web.run_app(app, host='127.0.0.1', port=18892, access_log=None, keepalive_timeout=5)


if __name__ == '__main__':
    main()
