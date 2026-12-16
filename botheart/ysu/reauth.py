"""Short-lived CAS login challenges, held only by the Fedora relay."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
import subprocess
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from botheart.ysu.cas_storage import credential_generation, read_cas_file, save_cas_file
from botheart.ysu.queries import _bounded

log = logging.getLogger(__name__)
CREDENTIAL_NAME = 'botheart-ysu-login'
_TTL = 180
_COOLDOWN = 1800
_MANUAL_START_COOLDOWN = 15.0
_CAPTCHA_REFRESH_COOLDOWN = 5.0
_MAX_COOLDOWN = 4 * 3600


class CASIPFrozen(Exception):
    pass


def _check_frozen_page(response, *args, **kwargs):
    destination = urlsplit(response.url)
    if (destination.scheme == 'https' and destination.hostname == 'cer.ysu.edu.cn'
            and destination.path.startswith('/authserver/')):
        raw_len = response.headers.get('Content-Length')
        if raw_len and raw_len.isdigit() and int(raw_len) > 2 * 1024 * 1024:
            raise ValueError('CAS response exceeds 2 MiB safety limit')
        body_text = (response.text or '')[:65536]
        if re.search(r'<title>\s*统一身份认证\s*IP\s*被\s*冻结\s*</title>', body_text, re.IGNORECASE):
            raise CASIPFrozen


class CASReauthentication:
    def __init__(self, cookie_path: Path, encrypted_path: Path):
        self.cookie_path = cookie_path
        self.frozen_file = cookie_path.with_suffix('.ip-frozen')
        self.pause_file = cookie_path.with_suffix('.sync-paused')
        self.encrypted_path = encrypted_path
        self.client = None
        self.challenge = None
        self.original = b''
        self.view = {'state': 'idle'}
        self.next_attempt = 0.0
        self._next_manual_attempt = 0.0
        self._next_captcha_refresh = 0.0
        self._fail_streak = 0
        self.expiry: asyncio.TimerHandle | None = None
        self.task: asyncio.Task | None = None
        self.lock = asyncio.Lock()

    def _credentials(self) -> tuple[str, str, str]:
        output = subprocess.run(
            ['systemd-creds', 'decrypt', '--user', f'--name={CREDENTIAL_NAME}', str(self.encrypted_path), '-'],
            check=True, capture_output=True, timeout=5,
        ).stdout
        data = json.loads(output)
        method = data['method']
        if method not in {'sms', 'cpdaily'}:
            raise ValueError('Unsupported verification method')
        return data['username'], data['password'], method
    def _start(self) -> dict:
        from requests import Session
        from ysu_sdk.cas import CASClient

        try:
            self.original = read_cas_file(self.cookie_path)
        except FileNotFoundError:
            self.original = b''
        credentials = self._credentials()
        session = Session()
        session.hooks['response'].append(_check_frozen_page)
        try:
            self.client = CASClient(session=_bounded(session, monotonic() + 20, https_hosts=('cer.ysu.edu.cn',)), timeout=6)
        except BaseException:
            session.close()
            raise
        captcha = self.client.fetch_captcha(credentials[0])
        if captcha is not None:
            if len(captcha.image_png) > 96 * 1024 or not captcha.image_png.startswith(b'\x89PNG\r\n\x1a\n'):
                raise ValueError('Invalid CAPTCHA image')
            return {'state': 'captcha', 'id': uuid4().hex, 'image': base64.b64encode(captcha.image_png).decode('ascii')}
        return self._password_step('', credentials)

    def _password_step(self, code: str, credentials: tuple[str, str, str] | None = None) -> dict:
        username, password, method = credentials if credentials is not None else self._credentials()
        _bounded(self.client.session, monotonic() + 20, https_hosts=('cer.ysu.edu.cn',))
        try:
            result = self.client.login_step1(username, password, captcha=code)
        finally:
            del password
        if result.authenticated:
            return self._save(self.client.credential())
        if not result.needs_mfa:
            raise ValueError('CAS did not describe the next login step')
        self.challenge = self.client.request_mfa_code(username, method=method)
        return {'state': 'mfa', 'id': uuid4().hex, 'method': method}

    def _mfa_step(self, code: str) -> dict:
        _bounded(self.client.session, monotonic() + 20, https_hosts=('cer.ysu.edu.cn',))
        return self._save(self.client.submit_mfa_code(self.challenge, code))

    def _save(self, credential) -> dict:
        if not any(c.name == 'CASTGC' and c.domain == 'cer.ysu.edu.cn' and c.value for c in credential.cookies):
            raise ValueError('CAS did not issue a login cookie')
        # Always persist fresh interactive login credential; never silently drop it on concurrent session rotation.
        save_cas_file(self.cookie_path, credential.to_json())
        try:
            self.pause_file.unlink(missing_ok=True)
        except OSError:
            pass
        self._fail_streak = 0
        self.next_attempt = 0.0
        self._next_manual_attempt = 0.0
        return {'state': 'ready'}

    def _close(self) -> None:
        if self.expiry is not None:
            self.expiry.cancel()
            self.expiry = None
        if self.client is not None:
            self.client.session.close()
            self.client = None
        self.challenge = None
        self.original = b''

    def _expire(self) -> None:
        self._close()
        self.view = {'state': 'expired'}

    async def _advance(self, step, *args) -> dict:
        if self.expiry is not None:
            self.expiry.cancel()
            self.expiry = None
        self.view = {'state': 'processing'}
        generation = credential_generation(self.cookie_path)
        try:
            self.view = await asyncio.to_thread(step, *args)
        except CASIPFrozen:
            save_cas_file(self.frozen_file, generation)
            log.warning('YSU CAS reported that the relay IP is frozen')
            self.view = {'state': 'idle'}
        except Exception as exc:
            log.warning('YSU interactive authentication failed (%s)', type(exc).__name__)
            self._fail_streak += 1
            backoff = min(_MAX_COOLDOWN, _COOLDOWN * (2 ** min(self._fail_streak - 1, 3)))
            self.next_attempt = max(self.next_attempt, monotonic() + backoff)
            self.view = {'state': 'failed'}
        if self.view['state'] in {'captcha', 'mfa'}:
            self.expiry = asyncio.get_running_loop().call_later(_TTL, self._expire)
        else:
            self._close()
        return await self.status()

    async def on_cas_rejected(self) -> None:
        if self.is_frozen():
            return
        if self.view.get('state') == 'ready':
            self.view = {'state': 'idle'}
        await self.start(manual=False)

    async def start(self, *, manual: bool = False) -> dict:
        if self.lock.locked() or (self.task is not None and not self.task.done()):
            return await self.status()
        if self.view['state'] in {'captcha', 'mfa'}:
            return await self.status()
        now = monotonic()
        if manual:
            if now < self._next_manual_attempt:
                return await self.status()
            self._next_manual_attempt = now + _MANUAL_START_COOLDOWN
        elif now < self.next_attempt:
            return await self.status()
        if not self.encrypted_path.is_file():
            self.view = {'state': 'unconfigured'}
            return self.view
        if not manual:
            self.next_attempt = now + _COOLDOWN
        self.view = {'state': 'processing'}
        self.task = asyncio.create_task(self._begin())
        return self.view

    async def refresh_captcha(self) -> dict:
        """显式换一张验证码：仅允许在有效 captcha 会话内使用独立短冷却换图，不借此发起新登录（R3-15）。"""
        if self.lock.locked() or (self.task is not None and not self.task.done()):
            return await self.status()
        if (await self.status())['state'] == 'ip_frozen':
            return {'state': 'ip_frozen'}
        if self.view.get('state') != 'captcha':
            return await self.status()
        if monotonic() < self._next_captcha_refresh:
            return await self.status()
        if not self.encrypted_path.is_file():
            self.view = {'state': 'unconfigured'}
            return self.view
        self._close()
        self._next_captcha_refresh = monotonic() + _CAPTCHA_REFRESH_COOLDOWN
        self.view = {'state': 'processing'}
        self.task = asyncio.create_task(self._begin())
        return self.view

    async def _begin(self) -> None:
        async with self.lock:
            await self._advance(self._start)

    def is_frozen(self) -> bool:
        try:
            frozen_generation = self.frozen_file.read_text(encoding='ascii')
        except FileNotFoundError:
            return False
        return frozen_generation == credential_generation(self.cookie_path)

    def is_sync_paused(self) -> bool:
        try:
            paused_generation = self.pause_file.read_text(encoding='ascii')
        except FileNotFoundError:
            return False
        generation = credential_generation(self.cookie_path)
        return bool(generation and paused_generation == generation)

    async def status(self) -> dict:
        if self.view['state'] in {'processing', 'captcha', 'mfa'}:
            return self.view
        if self.is_frozen():
            return {'state': 'ip_frozen'}
        if self.view.get('state') == 'ready' and self.is_sync_paused():
            self.view = {'state': 'idle'}
        return self.view

    async def submit(self, challenge_id: str, code: str) -> dict:
        if (await self.status())['state'] == 'ip_frozen':
            return {'state': 'ip_frozen'}
        if self.lock.locked():
            return {'state': 'processing'}
        async with self.lock:
            if self.view.get('id') != challenge_id:
                return {'state': 'stale'}
            step = self._password_step if self.view['state'] == 'captcha' else self._mfa_step
            return await self._advance(step, code)

    async def shutdown(self) -> None:
        task = getattr(self, 'task', None)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        async with self.lock:
            self._close()
