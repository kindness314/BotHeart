"""Fixed-operation HTTP handler for a private Fedora recovery socket."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import stat
import sys
from pathlib import Path

import aiohttp
from aiohttp import web

from botheart.douyin_recovery import streak_view
from botheart.douyin_recovery_chrome import AiohttpCDPClient, ChromeDouyinBrowser
from botheart.douyin_recovery_session import RecoverySession
from botheart.douyin_streak import (
    DouyinStreakService,
    MultiDouyinStreakService,
    StreakTargetConfig,
    load_multi_streak_config,
)


_OPS = ('status', 'start', 'poll', 'cancel')
_STREAK_OPS = ('status', 'renew', 'manual_renew', 'health', 'heal', 'heal_reload', 'confirm_recover')
_NO_STORE = {'Cache-Control': 'no-store'}
_log = logging.getLogger('botheart.douyin_recovery_relay')


def create_app(token, session, *, streak_service=None) -> web.Application:
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token):
        raise ValueError('Configure a dedicated recovery relay token')
    expected = 'Bearer ' + token

    def _require_auth(request: web.Request) -> None:
        offered = request.headers.getall('Authorization', [])
        if len(offered) != 1 or not offered[0].isascii() or not hmac.compare_digest(offered[0], expected):
            raise web.HTTPUnauthorized(headers=_NO_STORE)
        if (request.rel_url.raw_query_string or request.content_type != 'application/json'
                or request.headers.get('Content-Encoding', 'identity') != 'identity'):
            raise web.HTTPBadRequest(headers=_NO_STORE)

    async def recover(request):
        _require_auth(request)
        try:
            payload = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(headers=_NO_STORE) from None
        if (not isinstance(payload, dict) or set(payload) != {'op', 'device'}
                or payload['op'] not in _OPS or not isinstance(payload['device'], str)
                or not re.fullmatch(r'[a-f0-9]{64}', payload['device'])):
            raise web.HTTPBadRequest(headers=_NO_STORE)
        view = await session.run(payload['op'], payload['device'])
        return web.json_response(view, headers=_NO_STORE)

    async def streak(request):
        _require_auth(request)
        if streak_service is None:
            return web.json_response({'status': 'unconfigured', 'message': '抖音火花续签未配置'}, headers=_NO_STORE)
        try:
            payload = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(headers=_NO_STORE) from None
        if (not isinstance(payload, dict)
                or 'op' not in payload
                or not set(payload).issubset({'op', 'target'})
                or payload['op'] not in _STREAK_OPS):
            raise web.HTTPBadRequest(headers=_NO_STORE)
        op = payload['op']
        raw_target = payload.get('target', '')
        if raw_target is not None and (not isinstance(raw_target, str) or len(raw_target) > 64):
            raise web.HTTPBadRequest(headers=_NO_STORE)
        if op != 'confirm_recover' and 'target' in payload:
            raise web.HTTPBadRequest(headers=_NO_STORE)
        if op == 'status':
            result = await streak_service.inspect_status()
        elif op == 'health':
            result = await streak_service.health_check()
        elif op == 'heal':
            result = await streak_service.heal_browser(force_reload=False)
        elif op == 'heal_reload':
            result = await streak_service.heal_browser(force_reload=True)
        elif op == 'confirm_recover':
            result = await streak_service.confirm_recover(target_query=str(raw_target or '').strip())
        elif op == 'manual_renew':
            result = await streak_service.renew_once(manual=True)
        else:
            result = await streak_service.renew_once(manual=False)
        view = streak_view(result)
        if op in ('renew', 'manual_renew', 'heal', 'heal_reload', 'confirm_recover'):
            _log.warning('douyin streak op=%s status=%s message=%s', op, view.get('status'), view.get('message'))
        return web.json_response(view, headers=_NO_STORE)

    async def cleanup(_):
        await session.shutdown()

    app = web.Application(client_max_size=2048)
    app.router.add_post('/douyin/recovery', recover)
    app.router.add_post('/douyin/streak', streak)
    app.on_cleanup.append(cleanup)
    return app


def prepare_unix_socket(socket_path: str | Path) -> Path:
    """Validate and prepare a private Unix socket path without deleting regular files."""
    path = Path(socket_path)
    if not path.is_absolute():
        raise ValueError('Recovery socket path must be absolute')
    path.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(os, 'chmod'):
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    if path.exists() or path.is_symlink():
        st = path.lstat()
        if not stat.S_ISSOCK(st.st_mode):
            raise ValueError(f'Refusing to unlink non-socket path: {path}')
        path.unlink()
    return path


async def start_unix_site(app: web.Application, socket_path: str | Path) -> tuple[web.AppRunner, Path]:
    """Start an aiohttp UnixSite bound to a 0600 private socket (narrow umask around bind to prevent TOCTOU)."""
    path = prepare_unix_socket(socket_path)
    runner = web.AppRunner(app, access_log=None, keepalive_timeout=5)
    await runner.setup()
    old_umask = os.umask(0o077) if hasattr(os, 'umask') else None
    try:
        site = web.UnixSite(runner, str(path))
        await site.start()
        if hasattr(os, 'chmod'):
            os.chmod(path, 0o600)
    except BaseException:
        await runner.cleanup()
        raise
    finally:
        if old_umask is not None:
            os.umask(old_umask)
    return runner, path


def _default_socket_path() -> str:
    runtime = os.environ.get('XDG_RUNTIME_DIR', '').strip()
    if runtime:
        return str(Path(runtime) / 'botheart-douyin' / 'recovery.sock')
    return str(Path.home() / '.local' / 'state' / 'botheart-douyin' / 'recovery.sock')


def build_configured_app(environ: dict[str, str] | None = None) -> web.Application:
    env = os.environ if environ is None else environ
    token = env.get('BOTHEART_DOUYIN_RECOVERY_TOKEN', '')
    cdp_url = env.get('BOTHEART_DOUYIN_CHROME_CDP', 'http://127.0.0.1:9224')
    expected_account = env.get('BOTHEART_DOUYIN_EXPECTED_ACCOUNT', '')
    lifetime_raw = env.get('BOTHEART_DOUYIN_RECOVERY_LIFETIME', '60').strip()
    try:
        lifetime = int(lifetime_raw)
    except ValueError as exc:
        raise ValueError('Invalid BOTHEART_DOUYIN_RECOVERY_LIFETIME') from exc
    browser_lock = asyncio.Lock()
    cdp = AiohttpCDPClient(cdp_url)
    browser = ChromeDouyinBrowser(cdp, expected_account=expected_account)
    session = RecoverySession(browser, lifetime=lifetime, lock=browser_lock)

    streak_service = None
    state_raw = env.get('BOTHEART_DOUYIN_STREAK_STATE_FILE', '').strip()
    state_file = Path(state_raw) if state_raw else (Path.home() / '.local' / 'state' / 'botheart-douyin' / 'streak_attempts.json')
    targets_file_raw = env.get('BOTHEART_DOUYIN_STREAK_TARGETS_FILE', '').strip()
    if targets_file_raw:
        targets, auto_send, not_before = load_multi_streak_config(Path(targets_file_raw), state_file)
        streak_service = MultiDouyinStreakService(
            cdp,
            targets,
            state_file=state_file,
            auto_send_enabled=auto_send,
            not_before_date=not_before,
            lock=browser_lock,
        )
    else:
        conv_id = env.get('BOTHEART_DOUYIN_STREAK_CONV_ID', '').strip()
        owner_uid = env.get('BOTHEART_DOUYIN_STREAK_OWNER_UID', '').strip()
        owner_sec_uid = env.get('BOTHEART_DOUYIN_STREAK_OWNER_SEC_UID', '').strip()
        peer_sec_uid = env.get('BOTHEART_DOUYIN_STREAK_PEER_SEC_UID', '').strip()
        display_title = env.get('BOTHEART_DOUYIN_STREAK_TITLE', '').strip()
        if conv_id or owner_uid or peer_sec_uid or display_title:
            auto_send = env.get('BOTHEART_DOUYIN_STREAK_AUTO_SEND', '').strip().lower() == 'true'
            not_before = env.get('BOTHEART_DOUYIN_STREAK_NOT_BEFORE_DATE', '').strip()
            streak_service = DouyinStreakService(
                cdp,
                StreakTargetConfig(
                    conv_id=conv_id,
                    owner_uid=owner_uid,
                    owner_sec_uid=owner_sec_uid,
                    peer_sec_uid=peer_sec_uid,
                    display_title=display_title,
                    state_file=state_file,
                    auto_send_enabled=auto_send,
                    not_before_date=not_before,
                ),
                lock=browser_lock,
            )
    return create_app(token, session, streak_service=streak_service)


_PRECHECK_HEAL_OK_STATES = frozenset({'already_renewed', 'due'})
_PRECHECK_HEALTH_OK_STATES = frozenset({
    'already_renewed',
    'due',
    'broken_to_recover',
    'renewed_confirmed',
    'sent_confirmed',
    'scheduled_future',
})


def _precheck_exit_code(op: str, status: str) -> int:
    ok_states = _PRECHECK_HEALTH_OK_STATES if op == 'health' else _PRECHECK_HEAL_OK_STATES
    return 0 if status in ok_states else 1


async def _run_local_precheck(op: str = 'heal_reload') -> int:
    """Trigger safe local browser heal/reload via the running relay (shares service lock)."""
    token = os.environ.get('BOTHEART_DOUYIN_RECOVERY_TOKEN', '').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token):
        raise ValueError('Configure BOTHEART_DOUYIN_RECOVERY_TOKEN for precheck')
    headers = {'Authorization': f'Bearer {token}', 'Accept-Encoding': 'identity'}
    loopback_port = os.environ.get('BOTHEART_DOUYIN_RECOVERY_LOOPBACK_PORT', '').strip()
    timeout = aiohttp.ClientTimeout(total=30)
    if loopback_port:
        port = int(loopback_port)
        if not (1024 <= port <= 65535):
            raise ValueError(f'Invalid loopback port: {port}')
        url = f'http://127.0.0.1:{port}/douyin/streak'
        connector = None
    else:
        socket_path = os.environ.get('BOTHEART_DOUYIN_RECOVERY_SOCKET', '').strip() or _default_socket_path()
        url = 'http://localhost/douyin/streak'
        connector = aiohttp.UnixConnector(path=socket_path)
    async with aiohttp.ClientSession(
        connector=connector, timeout=timeout, trust_env=False,
        auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
    ) as session:
        async with session.post(url, json={'op': op}, allow_redirects=False, headers=headers) as resp:
            buf = bytearray()
            if hasattr(resp.content, 'iter_chunked'):
                async for chunk in resp.content.iter_chunked(4096):
                    remain = (16 * 1024) - len(buf)
                    if remain <= 0:
                        break
                    buf.extend(chunk[:remain])
            else:
                buf.extend(await resp.content.read(16 * 1024))
            body = bytes(buf).decode('utf-8', errors='replace')
            if resp.status != 200:
                _log.error('douyin precheck HTTP %s: %s', resp.status, body[:200])
                return 1
            data = json.loads(body)
            st = str(data.get('status') or '')
            _log.warning('douyin precheck op=%s status=%s message=%s', op, st, data.get('message'))
            return _precheck_exit_code(op, st)


def main() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] in ('--precheck', '--heal-reload', '--health'):
        op = 'health' if sys.argv[1] == '--health' else 'heal_reload'
        raise SystemExit(asyncio.run(_run_local_precheck(op)))
    app = build_configured_app()
    loopback_port = os.environ.get('BOTHEART_DOUYIN_RECOVERY_LOOPBACK_PORT', '').strip()
    if loopback_port:
        port = int(loopback_port)
        if not (1024 <= port <= 65535):
            raise ValueError('Loopback port must be in 1024..65535')
        web.run_app(app, host='127.0.0.1', port=port, access_log=None, keepalive_timeout=5)
        return
    socket_path = os.environ.get('BOTHEART_DOUYIN_RECOVERY_SOCKET', '').strip() or _default_socket_path()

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
