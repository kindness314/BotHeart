"""Loopback-only Chrome DevTools Protocol adapter for Douyin login recovery.

Supports both direct Chrome CDP (per-target webSocketDebuggerUrl) and
omp-browser-relay (browser-level /json/version WebSocket + Target.attachToTarget).

This adapter is strictly limited to recovery operations:
- inspect(): read-only state probe on https://www.douyin.com/chat
- open_qr(): capture the official login QR code when sign-out is confirmed
- close_qr(): dismiss or close the active QR challenge

It never reads private message bodies, cookies, tokens, or SMS codes, and
never signs out an existing authenticated session.
"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit

import aiohttp
from PIL import Image

_DOUYIN_CHAT_URL = 'https://www.douyin.com/chat'
_MAX_QR_B64_LEN = 96 * 1024
_MAX_QR_DIM = 1024

_INSPECT_SCRIPT = r"""
(() => {
  const visible = el => {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && getComputedStyle(el).visibility === 'visible';
  };
  const show = selector => Array.from(document.querySelectorAll(selector)).filter(visible);
  if (location.origin !== 'https://www.douyin.com' || location.pathname !== '/chat') {
    return { status: 'unavailable', accounts: [] };
  }
  const loginFields = show('input').map(el => String(el.placeholder || ''));
  const hasLoginForm = loginFields.some(label => /手机号|phone number/i.test(label))
    && loginFields.some(label => /验证码|verification code/i.test(label));
  const labels = new Set(
    show('h1,h2,h3,[role="heading"],div,span,p')
      .filter(el => el.childElementCount === 0
        && !el.closest('[data-e2e="msg-item-content"], [data-e2e="conversation-item"]'))
      .map(el => String(el.textContent || '').trim().toLowerCase())
  );
  const hasQrLogin = (labels.has('log in to douyin') && labels.has('scan to log in'))
    || (labels.has('登录抖音') && labels.has('扫码登录'));
  const hasLoginPrompt = hasLoginForm || hasQrLogin;

  const headers = show('.RightPanelHeadertitle');
  const conversations = show('[data-e2e="conversation-item"]');
  const hasChatShell = headers.length > 0 || conversations.length > 0;

  if (hasLoginPrompt && hasChatShell) {
    return { status: 'unavailable', accounts: [] };
  }
  if (hasLoginPrompt) {
    return { status: 'login_required', accounts: [] };
  }
  if (!hasChatShell) {
    return { status: 'unavailable', accounts: [] };
  }

  const accounts = new Set();
  const add = value => {
    if (typeof value === 'string' || typeof value === 'number') {
      const cleaned = String(value).trim();
      if (cleaned && cleaned.length <= 128) accounts.add(cleaned);
    }
  };
  for (const link of show('header a[href*="/user/"], nav a[href*="/user/"], [data-e2e="user-info"] a[href*="/user/"]')) {
    const href = String(link.getAttribute('href') || '');
    const match = href.match(/\/user\/([A-Za-z0-9._-]{4,128})/);
    if (match && match[1] !== 'self') add(match[1]);
  }
  for (const attr of ['data-sec-uid', 'data-uid', 'data-unique-id']) {
    for (const node of document.querySelectorAll(`[${attr}]`)) {
      if (!node.closest('[data-e2e="msg-item-content"], [data-e2e="conversation-item"]')) {
        add(node.getAttribute(attr));
      }
    }
  }
  const avatar = document.querySelector('[data-e2e="user-info"] img[alt], header [data-e2e*="avatar"] img[alt]');
  if (avatar && visible(avatar)) add(avatar.getAttribute('alt'));

  // Non-message React fiber account metadata on Douyin web chat shell.
  // Security: NEVER treat both endpoints of a single 1:1 conv.id as the logged-in
  // user (otherwise signing into a peer's account could pass as the owner).
  // Only accept unambiguous self-identity fields (owner_sec_uid, c2c_meta.userId)
  // or the strict intersection of UIDs across >= 2 distinct 1:1 conversations.
  const convPairs = new Map();
  const inspectConvSelf = conv => {
    if (!conv || typeof conv !== 'object') return;
    if (typeof conv.id === 'string' && conv.id.startsWith('0:1:')) {
      const parts = conv.id.split(':');
      if (parts.length >= 4 && parts[2] && parts[3] && parts[2] !== parts[3]) {
        convPairs.set(conv.id, [parts[2], parts[3]]);
      }
    }
    const ext = conv.ext || (conv.coreInfo && conv.coreInfo.innerExt);
    if (ext && typeof ext['a:freq_scene'] === 'string') {
      try {
        const fs = JSON.parse(ext['a:freq_scene']);
        if (fs && fs.c2c_meta && fs.c2c_meta.userId != null) add(String(fs.c2c_meta.userId));
      } catch (_) {}
    }
  };
  const probeNodes = [
    document.querySelector('.RightPanelHeadertitleContainer .commonStreakstreakContainer'),
    document.querySelector('.RightPanelHeadertitle'),
    ...Array.from(document.querySelectorAll('[data-e2e="conversation-item"]')).slice(0, 6),
  ].filter(Boolean);
  for (const node of probeNodes) {
    const fk = Object.keys(node).find(k => k.startsWith('__reactFiber$'));
    let cur = fk ? node[fk] : null;
    for (let d = 0; d < 14 && cur; d++) {
      const p = cur.memoizedProps;
      if (p && typeof p === 'object') {
        inspectConvSelf(p.conversation);
        inspectConvSelf(p.curConversation);
        if (p.opponentUserProfile && p.opponentUserProfile.owner_sec_uid) {
          add(p.opponentUserProfile.owner_sec_uid);
        }
      }
      cur = cur.return;
    }
  }
  if (convPairs.size >= 2) {
    const pairList = Array.from(convPairs.values());
    for (const uid of pairList[0]) {
      if (pairList.every(pair => pair.includes(uid))) add(uid);
    }
  }

  return { status: 'authenticated', accounts: Array.from(accounts) };
})()
"""

_PREPARE_QR_SCRIPT = r"""
(() => {
  const visible = el => {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && getComputedStyle(el).visibility === 'visible';
  };
  const insideChat = el => Boolean(el.closest('[data-e2e="msg-item-content"], [data-e2e="conversation-item"]'));
  const findQrRect = () => {
    const candidates = Array.from(document.querySelectorAll('img, canvas'))
      .filter(el => visible(el) && !insideChat(el))
      .map(el => {
        const rect = el.getBoundingClientRect();
        const ratio = rect.width / rect.height;
        const alt = String(el.getAttribute('alt') || '').toLowerCase();
        const cls = String(el.className || '').toLowerCase();
        const aria = String(el.getAttribute('aria-label') || '').toLowerCase();
        const hint = /qr|qrcode|扫码|二维码|login/.test(`${alt} ${cls} ${aria}`);
        return { rect, ratio, hint, area: rect.width * rect.height };
      })
      .filter(item => item.rect.width >= 96 && item.rect.width <= 520
        && item.rect.height >= 96 && item.rect.height <= 520
        && item.ratio >= 0.85 && item.ratio <= 1.15);
    candidates.sort((a, b) => Number(b.hint) - Number(a.hint) || a.area - b.area);
    const chosen = candidates.find(item => item.hint) || (candidates.length === 1 ? candidates[0] : null);
    if (!chosen) return null;
    const pad = 8;
    return {
      x: Math.max(0, Math.floor(chosen.rect.x - pad)),
      y: Math.max(0, Math.floor(chosen.rect.y - pad)),
      width: Math.ceil(chosen.rect.width + pad * 2),
      height: Math.ceil(chosen.rect.height + pad * 2),
      scale: 1,
    };
  };
  let rect = findQrRect();
  if (rect) return { found: true, clicked: false, clip: rect };
  const switchers = Array.from(document.querySelectorAll('button, [role="tab"], [role="button"], div, span'))
    .filter(el => visible(el) && !insideChat(el) && el.childElementCount === 0)
    .filter(el => /^(扫码登录|scan to log in)$/i.test(String(el.textContent || '').trim()));
  if (switchers.length === 1 && typeof switchers[0].click === 'function') {
    switchers[0].click();
    return { found: false, clicked: true, clip: null };
  }
  return { found: false, clicked: false, clip: null };
})()
"""

_FIND_QR_SCRIPT = r"""
(() => {
  const visible = el => {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && getComputedStyle(el).visibility === 'visible';
  };
  const insideChat = el => Boolean(el.closest('[data-e2e="msg-item-content"], [data-e2e="conversation-item"]'));
  const candidates = Array.from(document.querySelectorAll('img, canvas'))
    .filter(el => visible(el) && !insideChat(el))
    .map(el => {
      const rect = el.getBoundingClientRect();
      const ratio = rect.width / rect.height;
      const alt = String(el.getAttribute('alt') || '').toLowerCase();
      const cls = String(el.className || '').toLowerCase();
      const aria = String(el.getAttribute('aria-label') || '').toLowerCase();
      const hint = /qr|qrcode|扫码|二维码|login/.test(`${alt} ${cls} ${aria}`);
      return { rect, ratio, hint, area: rect.width * rect.height };
    })
    .filter(item => item.rect.width >= 96 && item.rect.width <= 520
      && item.rect.height >= 96 && item.rect.height <= 520
      && item.ratio >= 0.85 && item.ratio <= 1.15);
  candidates.sort((a, b) => Number(b.hint) - Number(a.hint) || a.area - b.area);
  const chosen = candidates.find(item => item.hint) || (candidates.length === 1 ? candidates[0] : null);
  if (!chosen) return null;
  const pad = 8;
  return {
    x: Math.max(0, Math.floor(chosen.rect.x - pad)),
    y: Math.max(0, Math.floor(chosen.rect.y - pad)),
    width: Math.ceil(chosen.rect.width + pad * 2),
    height: Math.ceil(chosen.rect.height + pad * 2),
    scale: 1,
  };
})()
"""

_DISMISS_QR_SCRIPT = r"""
(() => {
  const visible = el => {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && getComputedStyle(el).visibility === 'visible';
  };
  const insideChat = el => Boolean(el.closest('[data-e2e="msg-item-content"], [data-e2e="conversation-item"]'));
  const smsSwitch = Array.from(document.querySelectorAll('button, [role="tab"], [role="button"], div, span'))
    .filter(el => visible(el) && !insideChat(el) && el.childElementCount === 0)
    .filter(el => /^(验证码登录|手机号登录|phone|sms)$/i.test(String(el.textContent || '').trim()));
  if (smsSwitch.length === 1 && typeof smsSwitch[0].click === 'function') {
    smsSwitch[0].click();
    return 'switched';
  }
  return 'none';
})()
"""


def validate_loopback_cdp_url(cdp_url: str) -> str:
    """Ensure the CDP base URL points only to http://127.0.0.1 or http://localhost."""
    parsed = urlsplit(cdp_url.strip())
    if (
        parsed.scheme != 'http'
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ('', '/')
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError('CDP URL must be a plain loopback http://host:port origin')
    host = parsed.hostname.lower()
    if host != 'localhost':
        try:
            addr = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError('CDP URL must use localhost or a loopback IP') from exc
        if not addr.is_loopback:
            raise ValueError('CDP URL must use a loopback address')
    port = parsed.port
    if port is None or not (1 <= port <= 65535):
        raise ValueError('CDP URL must specify an explicit loopback port')
    out_host = f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
    return f'http://{out_host}:{port}'


def _is_douyin_chat_url(url: str) -> bool:
    parsed = urlsplit(url or '')
    return (
        parsed.scheme == 'https'
        and parsed.hostname == 'www.douyin.com'
        and parsed.port in (None, 443)
        and parsed.username is None
        and parsed.password is None
        and parsed.path == '/chat'
    )


def _normalize_qr_png(raw_b64: str) -> str:
    """Validate and compact a captured QR screenshot into a bounded single-frame PNG."""
    raw = base64.b64decode(raw_b64, validate=True)
    with Image.open(BytesIO(raw), formats=['PNG']) as img:
        if img.n_frames != 1 or img.width < 1 or img.height < 1 or img.width > 4096 or img.height > 4096:
            raise ValueError('Invalid QR screenshot')
        gray = img.convert('L')
    if gray.width > _MAX_QR_DIM or gray.height > _MAX_QR_DIM:
        gray.thumbnail((_MAX_QR_DIM, _MAX_QR_DIM), Image.Resampling.NEAREST)
    for size in (None, 360, 280):
        candidate = gray if size is None else gray.resize((min(gray.width, size), min(gray.height, size)),
                                                          Image.Resampling.NEAREST)
        out = BytesIO()
        candidate.save(out, format='PNG', optimize=True)
        encoded = base64.b64encode(out.getvalue()).decode('ascii')
        if len(encoded) <= _MAX_QR_B64_LEN:
            return encoded
    raise ValueError('QR PNG exceeds allowed size limit')


@dataclass(frozen=True)
class CDPTargetRef:
    """Identifies either a direct target WebSocket URL or an attached browser-level target."""
    ws_url: str
    target_id: str = ''


class CDPClient(Protocol):
    async def list_targets(self) -> list[dict[str, Any]]: ...
    async def evaluate(self, target: str | CDPTargetRef, expression: str) -> Any: ...
    async def capture_screenshot(self, target: str | CDPTargetRef, clip: dict[str, Any]) -> str: ...
    async def reload(self, target: str | CDPTargetRef) -> None: ...


class MidnightCrossedBeforePublish(RuntimeError):
    """Raised when Asia/Shanghai calendar date rolls over before actual publish click."""


class PreSendAbortedError(RuntimeError):
    """Raised when send aborts strictly BEFORE typing or publishing (guaranteed zero side effects)."""


class AiohttpCDPClient:
    """Minimal loopback-only Chrome DevTools Protocol client over aiohttp."""

    def __init__(self, cdp_url: str, *, timeout: float = 10.0, wall: Callable[[], float] | None = None) -> None:
        self._base_url = validate_loopback_cdp_url(cdp_url)
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._wall = wall or time.time

    def _validate_ws_url(self, ws_url: str) -> str:
        parsed = urlsplit(ws_url)
        base = urlsplit(self._base_url)
        if (
            parsed.scheme != 'ws'
            or parsed.username is not None
            or parsed.password is not None
            or parsed.hostname != base.hostname
            or parsed.port != base.port
        ):
            raise ValueError('Refusing non-loopback CDP WebSocket target')
        return ws_url

    async def _browser_ws_url(self, session: aiohttp.ClientSession) -> str:
        async with session.get(f'{self._base_url}/json/version', allow_redirects=False) as resp:
            if resp.status != 200:
                raise OSError(f'CDP /json/version returned HTTP {resp.status}')
            data = await resp.json()
            ws_url = data.get('webSocketDebuggerUrl') if isinstance(data, dict) else None
            if not isinstance(ws_url, str) or not ws_url:
                raise OSError('CDP /json/version missing webSocketDebuggerUrl')
            return self._validate_ws_url(ws_url)

    async def list_targets(self) -> list[dict[str, Any]]:
        async with aiohttp.ClientSession(timeout=self._timeout, trust_env=False,
                                         cookie_jar=aiohttp.DummyCookieJar()) as session:
            async with session.get(f'{self._base_url}/json/list', allow_redirects=False) as resp:
                if resp.status != 200:
                    raise OSError(f'CDP /json/list returned HTTP {resp.status}')
                data = await resp.json()
                if not isinstance(data, list):
                    return []
                # For relays like omp-browser-relay that omit per-target ws URLs,
                # enrich page targets with browser-level ws URL + target id.
                needs_browser_ws = any(
                    isinstance(t, dict) and t.get('type') == 'page'
                    and not t.get('webSocketDebuggerUrl') and t.get('id')
                    for t in data
                )
                browser_ws = await self._browser_ws_url(session) if needs_browser_ws else ''
                enriched = []
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    copy = dict(item)
                    if not copy.get('webSocketDebuggerUrl') and browser_ws and copy.get('id'):
                        copy['_browserWsUrl'] = browser_ws
                    enriched.append(copy)
                return enriched

    async def _recv_with_timeout(self, ws: aiohttp.ClientWebSocketResponse, method: str) -> aiohttp.WSMessage:
        read_timeout = float(self._timeout.total or 15.0) if self._timeout else 15.0
        try:
            return await asyncio.wait_for(ws.receive(), timeout=max(5.0, min(read_timeout, 25.0)))
        except TimeoutError as exc:
            raise TimeoutError(f'CDP {method} timed out waiting for browser response') from exc

    async def _send_cdp_commands(
        self,
        target: str | CDPTargetRef,
        commands: list[tuple[str, dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        ref = CDPTargetRef(ws_url=target) if isinstance(target, str) else target
        target_ws = self._validate_ws_url(ref.ws_url)
        results: list[dict[str, Any]] = []
        async with aiohttp.ClientSession(timeout=self._timeout, trust_env=False,
                                         cookie_jar=aiohttp.DummyCookieJar()) as session:
            async with session.ws_connect(target_ws, max_msg_size=4 * 1024 * 1024) as ws:
                next_id = 1
                session_id = ''
                if ref.target_id:
                    await ws.send_json({
                        'id': next_id,
                        'method': 'Target.attachToTarget',
                        'params': {'targetId': ref.target_id, 'flatten': True},
                    })
                    attach_id = next_id
                    next_id += 1
                    attach_deadline = time.monotonic() + float(self._timeout.total or 10.0)
                    while True:
                        if time.monotonic() >= attach_deadline:
                            raise TimeoutError('CDP Target.attachToTarget overall deadline exceeded')
                        msg = await self._recv_with_timeout(ws, 'Target.attachToTarget')
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            payload = json.loads(msg.data)
                            if payload.get('id') == attach_id:
                                if 'error' in payload:
                                    raise RuntimeError('CDP Target.attachToTarget failed')
                                session_id = str((payload.get('result') or {}).get('sessionId') or '')
                                break
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                            raise OSError('CDP closed during attach')
                    if not session_id:
                        raise RuntimeError('CDP attach did not return sessionId')

                for method, params in commands:
                    cmd_id = next_id
                    next_id += 1
                    req: dict[str, Any] = {'id': cmd_id, 'method': method, 'params': params}
                    if session_id:
                        req['sessionId'] = session_id
                    await ws.send_json(req)
                    got = False
                    cmd_deadline = time.monotonic() + float(self._timeout.total or 10.0)
                    while True:
                        if time.monotonic() >= cmd_deadline:
                            raise TimeoutError(f'CDP {method} overall deadline exceeded')
                        msg = await self._recv_with_timeout(ws, method)
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            payload = json.loads(msg.data)
                            if payload.get('id') == cmd_id:
                                if 'error' in payload:
                                    raise RuntimeError(f'CDP {method} failed')
                                res = payload.get('result')
                                results.append(res if isinstance(res, dict) else {})
                                got = True
                                break
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                            break
                    if not got:
                        raise OSError(f'CDP {method} closed before response')
        return results

    async def _send_cdp(self, target: str | CDPTargetRef, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return (await self._send_cdp_commands(target, [(method, params or {})]))[0]

    async def evaluate(self, target: str | CDPTargetRef, expression: str, *, await_promise: bool = True) -> Any:
        result = await self._send_cdp(target, 'Runtime.evaluate', {
            'expression': expression,
            'returnByValue': True,
            'awaitPromise': await_promise,
        })
        if 'exceptionDetails' in result:
            raise RuntimeError('CDP evaluation raised exception')
        remote = result.get('result')
        return remote.get('value') if isinstance(remote, dict) else None

    async def capture_screenshot(self, target: str | CDPTargetRef, clip: dict[str, Any]) -> str:
        result = await self._send_cdp(target, 'Page.captureScreenshot', {
            'format': 'png',
            'clip': clip,
            'fromSurface': True,
        })
        data = result.get('data')
        if not isinstance(data, str) or not data:
            raise RuntimeError('CDP screenshot returned empty payload')
        return data

    async def reload(self, target: str | CDPTargetRef) -> None:
        await self._send_cdp(target, 'Page.reload', {'ignoreCache': False})

    async def navigate(self, target: str | CDPTargetRef, url: str) -> None:
        await self._send_cdp(target, 'Page.navigate', {'url': url})

    async def create_target(self, url: str) -> CDPTargetRef:
        async with aiohttp.ClientSession(timeout=self._timeout, trust_env=False,
                                         cookie_jar=aiohttp.DummyCookieJar()) as session:
            browser_ws = await self._browser_ws_url(session)
            async with session.ws_connect(browser_ws, max_msg_size=4 * 1024 * 1024) as ws:
                await ws.send_json({
                    'id': 1,
                    'method': 'Target.createTarget',
                    'params': {'url': url},
                })
                deadline = time.monotonic() + float(self._timeout.total or 10.0)
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('CDP Target.createTarget overall deadline exceeded')
                    msg = await self._recv_with_timeout(ws, 'Target.createTarget')
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        payload = json.loads(msg.data)
                        if payload.get('id') == 1:
                            if 'error' in payload:
                                raise RuntimeError('CDP Target.createTarget failed')
                            tid = str((payload.get('result') or {}).get('targetId') or '')
                            if not tid:
                                raise RuntimeError('CDP Target.createTarget returned empty targetId')
                            return CDPTargetRef(ws_url=browser_ws, target_id=tid)
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                        break
        raise OSError('CDP closed during Target.createTarget')

    async def close_target(self, target_id: str) -> None:
        if not target_id:
            return
        async with aiohttp.ClientSession(timeout=self._timeout, trust_env=False,
                                         cookie_jar=aiohttp.DummyCookieJar()) as session:
            browser_ws = await self._browser_ws_url(session)
            async with session.ws_connect(browser_ws, max_msg_size=4 * 1024 * 1024) as ws:
                await ws.send_json({
                    'id': 1,
                    'method': 'Target.closeTarget',
                    'params': {'targetId': target_id},
                })
                deadline = time.monotonic() + float(self._timeout.total or 10.0)
                while True:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('CDP Target.closeTarget overall deadline exceeded')
                    msg = await self._recv_with_timeout(ws, 'Target.closeTarget')
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        payload = json.loads(msg.data)
                        if payload.get('id') == 1:
                            return
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                        break

    async def clear_and_type(self, target: str | CDPTargetRef, x: float, y: float, text: str) -> None:
        """Click an input at viewport CSS coordinates, clear existing value, and insert text."""
        await self._send_cdp_commands(target, [
            ('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': x, 'y': y}),
            ('Input.dispatchMouseEvent', {'type': 'mousePressed', 'x': x, 'y': y, 'button': 'left', 'buttons': 1, 'clickCount': 1}),
            ('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': x, 'y': y, 'button': 'left', 'buttons': 0, 'clickCount': 1}),
            ('Input.dispatchKeyEvent', {
                'type': 'rawKeyDown', 'key': 'a', 'code': 'KeyA',
                'windowsVirtualKeyCode': 65, 'nativeVirtualKeyCode': 65, 'modifiers': 2,
            }),
            ('Input.dispatchKeyEvent', {
                'type': 'keyUp', 'key': 'a', 'code': 'KeyA',
                'windowsVirtualKeyCode': 65, 'nativeVirtualKeyCode': 65, 'modifiers': 2,
            }),
            ('Input.dispatchKeyEvent', {
                'type': 'rawKeyDown', 'key': 'Backspace', 'code': 'Backspace',
                'windowsVirtualKeyCode': 8, 'nativeVirtualKeyCode': 8,
            }),
            ('Input.dispatchKeyEvent', {
                'type': 'keyUp', 'key': 'Backspace', 'code': 'Backspace',
                'windowsVirtualKeyCode': 8, 'nativeVirtualKeyCode': 8,
            }),
            ('Input.insertText', {'text': text}),
        ])

    async def click_and_send_text(
        self,
        target: str | CDPTargetRef,
        x: float,
        y: float,
        text: str,
        *,
        expected_conv_id: str = '',
        expected_date: str = '',
    ) -> None:
        """Focus the unique visible editor panel, insert text, and atomically verify panel convId + date + text + publish."""
        from datetime import datetime, timezone, timedelta

        sh_tz = timezone(timedelta(hours=8))

        def _check_sh_date() -> None:
            if expected_date:
                cur = datetime.fromtimestamp(self._wall(), sh_tz).date().isoformat()
                if cur != expected_date:
                    raise MidnightCrossedBeforePublish(f'Shanghai date changed from {expected_date} to {cur} before publish')

        _check_sh_date()
        expected_conv_json = json.dumps(expected_conv_id)
        # 以唯一可见的右侧消息编辑器所在面板为身份、正文与发布按钮的统一核验范围，统一 curConversation 提取规则（R4-03）
        panel_guard_fn = (
            "const findUniqueVisibleEditor = () => {"
            " const all = Array.from(document.querySelectorAll('.messageEditorinputArea')).filter(el => {"
            "   const r = el.getBoundingClientRect();"
            "   return r && r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';"
            " });"
            " if (all.length !== 1) return { err: all.length === 0 ? 'conv_missing' : 'panel_ambiguous' };"
            " const ed = all[0];"
            " const panel = ed.closest('.componentsRightPanelinputArea') || ed.parentElement || ed;"
            " return { ed, panel };"
            "};"
            "const verifyEditorConv = (ed, exp) => {"
            " if (!exp) return 'ok';"
            " let cur = ed;"
            " const found = new Set();"
            " const addIfConv = v => {"
            "   if (typeof v !== 'string') return;"
            "   if (v.startsWith('0:1:')) found.add(v);"
            " };"
            " for (let d = 0; cur && d < 24; d++, cur = cur.parentElement) {"
            "   const fk = Object.keys(cur).find(k => k.startsWith('__reactFiber'));"
            "   if (!fk) continue;"
            "   let f = cur[fk];"
            "   for (let s = 0; f && s < 28; s++, f = f.return) {"
            "     const p = f.memoizedProps || {};"
            "     const c = p.curConversation || p.conversation || p.conv || p.currentConversation;"
            "     if (c && typeof c === 'object') addIfConv(c.id || c.conversationId || c.convId);"
            "     if (p.data && typeof p.data === 'object') addIfConv(p.data.id || p.data.conversationId || p.data.convId);"
            "     addIfConv(p.conversationId);"
            "   }"
            " }"
            " if (found.size === 0) return 'conv_missing';"
            " if (found.size === 1 && found.has(exp)) return 'ok';"
            " return 'conv_mismatch';"
            "};"
        )
        if expected_conv_id:
            pre_check = await self.evaluate(
                target,
                f"(() => {{ {panel_guard_fn} const u = findUniqueVisibleEditor(); if (u.err) return u.err; return verifyEditorConv(u.ed, {expected_conv_json}); }})()",
            )
            if pre_check != 'ok':
                raise PreSendAbortedError(f'Active conversation guard failed before typing: {pre_check}')
        _check_sh_date()
        # 聚焦并实时校验编辑器身份、空白、无遮挡（对最终实际点击坐标做 elementFromPoint）与焦点归属；绝不提前 .click()，失败即零副作用中止（R5-02 / R6-01）
        focus_and_locate_js = (
            f"(() => {{"
            f" {panel_guard_fn}"
            f" const u = findUniqueVisibleEditor();"
            f" if (u.err) return {{ ok: false, reason: u.err }};"
            f" const guard = verifyEditorConv(u.ed, {expected_conv_json});"
            f" if (guard !== 'ok') return {{ ok: false, reason: guard }};"
            f" const curText = String(u.ed.textContent || '').replace(/[\\u200B-\\u200D\\uFEFF]/g, '').trim();"
            f" const hasMediaDraft = !!(u.ed.querySelector && u.ed.querySelector('img,video,canvas,[data-e2e*=\"image\"],[data-e2e*=\"file\"]'));"
            f" if (curText.length > 0 || hasMediaDraft) return {{ ok: false, reason: 'draft_not_empty' }};"
            f" const focusEl = (u.ed.querySelector && u.ed.querySelector('[contenteditable=\"true\"], [contenteditable=\"plaintext-only\"], [contenteditable=\"\"]')) || u.ed;"
            f" const boxEl = (() => {{ const fr = focusEl.getBoundingClientRect ? focusEl.getBoundingClientRect() : null; return (fr && fr.width > 0 && fr.height > 0) ? focusEl : u.ed; }})();"
            f" const r0 = boxEl.getBoundingClientRect();"
            f" if (!r0 || r0.width <= 0 || r0.height <= 0) return {{ ok: false, reason: 'editor_hidden' }};"
            f" const checkPt = (r) => {{"
            f"   const cx = Math.round(r.left + Math.min(40, r.width / 2));"
            f"   const cy = Math.round(r.top + r.height / 2);"
            f"   const hit = document.elementFromPoint(cx, cy);"
            f"   const owned = !!(hit && (hit === u.ed || u.ed.contains(hit)));"
            f"   return {{ cx, cy, owned }};"
            f" }};"
            f" const p0 = checkPt(r0);"
            f" if (!p0.owned) return {{ ok: false, reason: 'editor_obscured' }};"
            f" if (typeof focusEl.focus === 'function') focusEl.focus();"
            f" if (!u.ed.isConnected) return {{ ok: false, reason: 'editor_detached' }};"
            f" let ae = document.activeElement;"
            f" if (!ae || (ae !== u.ed && !u.ed.contains(ae))) {{"
            f"   if (focusEl !== u.ed && typeof u.ed.focus === 'function') u.ed.focus();"
            f"   ae = document.activeElement;"
            f" }}"
            f" if (!ae || (ae !== u.ed && !u.ed.contains(ae))) return {{ ok: false, reason: 'focus_failed' }};"
            f" const r1 = boxEl.getBoundingClientRect();"
            f" if (!r1 || r1.width <= 0 || r1.height <= 0) return {{ ok: false, reason: 'editor_hidden' }};"
            f" const p1 = checkPt(r1);"
            f" if (!p1.owned) return {{ ok: false, reason: 'editor_obscured' }};"
            f" return {{ ok: true, x: p1.cx, y: p1.cy }};"
            f"}})()"
        )
        focus_res = await self.evaluate(target, focus_and_locate_js)
        import math as _math
        if (
            not isinstance(focus_res, dict)
            or focus_res.get('ok') is not True
            or type(focus_res.get('x')) not in (int, float)
            or type(focus_res.get('y')) not in (int, float)
            or not _math.isfinite(float(focus_res['x']))
            or not _math.isfinite(float(focus_res['y']))
        ):
            reason = focus_res.get('reason') if isinstance(focus_res, dict) else focus_res
            raise PreSendAbortedError(f'Editor focus/readiness check failed before typing: {reason}')
        fx = float(focus_res['x'])
        fy = float(focus_res['y'])
        _check_sh_date()
        async def _cleanup_unsubmitted_draft() -> None:
            """若刚键入的固定文本因跨午夜/无发布按钮未发出，仅在确认输入框内容仍完全等于该文本时安全退格清空，避免次日永久 draft_not_empty。"""
            try:
                can_clear = await self.evaluate(
                    target,
                    f"(() => {{"
                    f" {panel_guard_fn}"
                    f" const u = findUniqueVisibleEditor();"
                    f" if (u.err) return false;"
                    f" if (verifyEditorConv(u.ed, {expected_conv_json}) !== 'ok') return false;"
                    f" const raw = String(u.ed.textContent || '').replace(/[\\u200B-\\u200D\\uFEFF]/g, '').trim();"
                    f" if (raw !== {json.dumps(text)}) return false;"
                    f" u.ed.focus();"
                    f" const ae = document.activeElement;"
                    f" return Boolean(ae && (ae === u.ed || u.ed.contains(ae)));"
                    f"}})()",
                )
                if can_clear is True:
                    await self._send_cdp_commands(target, [
                        ('Input.dispatchKeyEvent', {
                            'type': 'rawKeyDown', 'key': 'a', 'code': 'KeyA',
                            'windowsVirtualKeyCode': 65, 'nativeVirtualKeyCode': 65, 'modifiers': 2,
                        }),
                        ('Input.dispatchKeyEvent', {
                            'type': 'keyUp', 'key': 'a', 'code': 'KeyA',
                            'windowsVirtualKeyCode': 65, 'nativeVirtualKeyCode': 65, 'modifiers': 2,
                        }),
                        ('Input.dispatchKeyEvent', {
                            'type': 'rawKeyDown', 'key': 'Backspace', 'code': 'Backspace',
                            'windowsVirtualKeyCode': 8, 'nativeVirtualKeyCode': 8,
                        }),
                        ('Input.dispatchKeyEvent', {
                            'type': 'keyUp', 'key': 'Backspace', 'code': 'Backspace',
                            'windowsVirtualKeyCode': 8, 'nativeVirtualKeyCode': 8,
                        }),
                    ])
            except Exception:
                pass

        await self._send_cdp_commands(target, [
            ('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': fx, 'y': fy}),
            ('Input.dispatchMouseEvent', {'type': 'mousePressed', 'x': fx, 'y': fy, 'button': 'left', 'buttons': 1, 'clickCount': 1}),
            ('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': fx, 'y': fy, 'button': 'left', 'buttons': 0, 'clickCount': 1}),
            ('Input.insertText', {'text': text}),
        ])
        try:
            _check_sh_date()
        except MidnightCrossedBeforePublish:
            await _cleanup_unsubmitted_draft()
            raise
        expected_json = json.dumps(text)
        expected_date_json = json.dumps(expected_date)
        # 在同一次浏览器异步 JS 执行中轮询等待 React 渲染正文与发布按钮（最多 ~960ms），再原子完成身份/正文/按钮/UTC+8日期核验与发布点击（R4-03 / R5-07）
        publish_js = (
            f"(async () => {{"
            f" {panel_guard_fn}"
            f" const wait = ms => new Promise(r => setTimeout(r, ms));"
            f" let lastErr = 'no_btn';"
            f" for (let attempt = 0; attempt < 8; attempt++) {{"
            f"   const u = findUniqueVisibleEditor();"
            f"   if (u.err) return u.err;"
            f"   const guard = verifyEditorConv(u.ed, {expected_conv_json});"
            f"   if (guard !== 'ok') return guard;"
            f"   const raw = String(u.ed.textContent || '').replace(/[\\u200B-\\u200D\\uFEFF]/g, '').trim();"
            f"   if (raw !== {expected_json}) {{ lastErr = 'text_mismatch'; await wait(120); continue; }}"
            f"   const btns = Array.from(u.panel.querySelectorAll('[class*=\"messageMsgInputpublishBtn\"]'));"
            f"   if (btns.length !== 1) {{ lastErr = 'no_btn'; await wait(120); continue; }}"
            f"   const expDate = {expected_date_json};"
            f"   if (expDate) {{"
            f"     try {{"
            f"       const nowMs = Date.now();"
            f"       if (!Number.isFinite(nowMs)) return 'date_check_failed';"
            f"       const d = new Date(nowMs + 8 * 3600 * 1000);"
            f"       const shNow = d.getUTCFullYear() + '-' + String(d.getUTCMonth() + 1).padStart(2, '0') + '-' + String(d.getUTCDate()).padStart(2, '0');"
            f"       if (shNow !== expDate) return 'midnight_crossed';"
            f"     }} catch (_e) {{"
            f"       return 'date_check_failed';"
            f"     }}"
            f"   }}"
            f"   btns[0].dispatchEvent(new MouseEvent('click', {{ bubbles: true, cancelable: true, view: window }}));"
            f"   return 'clicked_btn';"
            f" }}"
            f" return lastErr;"
            f"}})()"
        )
        res = await self.evaluate(target, publish_js)
        if res == 'clicked_btn':
            return
        if res in ('midnight_crossed', 'date_check_failed'):
            await _cleanup_unsubmitted_draft()
            raise MidnightCrossedBeforePublish(f'Browser Shanghai date guard rejected publish: {res}')
        if res == 'text_mismatch':
            await _cleanup_unsubmitted_draft()
            raise RuntimeError('Editor did not receive expected text before send')
        if res in ('conv_mismatch', 'conv_missing', 'panel_ambiguous'):
            raise RuntimeError(f'Active conversation guard failed before publish: {res}')
        if expected_conv_id:
            await _cleanup_unsubmitted_draft()
            # 受白名单身份约束的自动发送禁止在缺少发布按钮时走无原子守卫的 Enter 降级
            raise RuntimeError('Publish button unavailable; refusing unguarded Enter fallback')
        await self._send_cdp_commands(target, [
            ('Input.dispatchKeyEvent', {
                'type': 'rawKeyDown', 'key': 'Enter', 'code': 'Enter',
                'windowsVirtualKeyCode': 13, 'nativeVirtualKeyCode': 13, 'text': '\r',
            }),
            ('Input.dispatchKeyEvent', {
                'type': 'keyUp', 'key': 'Enter', 'code': 'Enter',
                'windowsVirtualKeyCode': 13, 'nativeVirtualKeyCode': 13,
            }),
        ])

    async def click_point(self, target: str | CDPTargetRef, x: float, y: float) -> None:
        commands: list[tuple[str, dict[str, Any]]] = [
            ('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': x, 'y': y}),
            ('Input.dispatchMouseEvent', {'type': 'mousePressed', 'x': x, 'y': y, 'button': 'left', 'buttons': 1, 'clickCount': 1}),
            ('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': x, 'y': y, 'button': 'left', 'buttons': 0, 'clickCount': 1}),
        ]
        await self._send_cdp_commands(target, commands)


def list_douyin_chat_targets(targets: list[dict[str, Any]]) -> list[tuple[str, str | CDPTargetRef]]:
    """Return all matching Douyin /chat page targets as (target_id, ref)."""
    matches: list[tuple[str, str | CDPTargetRef]] = []
    for target in targets:
        if not isinstance(target, dict) or target.get('type') != 'page':
            continue
        if not _is_douyin_chat_url(str(target.get('url') or '')):
            continue
        tid = str(target.get('id') or '')
        direct_ws = target.get('webSocketDebuggerUrl')
        if isinstance(direct_ws, str) and direct_ws:
            matches.append((tid, direct_ws))
            continue
        browser_ws = target.get('_browserWsUrl')
        if isinstance(browser_ws, str) and browser_ws and tid:
            matches.append((tid, CDPTargetRef(ws_url=browser_ws, target_id=tid)))
    return matches


def resolve_douyin_chat_target(targets: list[dict[str, Any]]) -> str | CDPTargetRef | None:
    """Return the unique Douyin /chat target, failing closed on zero or multiple matches."""
    matches = list_douyin_chat_targets(targets)
    return matches[0][1] if len(matches) == 1 else None


async def heal_douyin_chat_targets(cdp: Any, *, force_reload: bool = False) -> dict[str, Any]:
    """Safely heal duplicate, missing, or stale Douyin /chat tabs without ever signing out or sending."""
    targets = await cdp.list_targets()
    matches = list_douyin_chat_targets(targets)
    closed_duplicates = 0
    created_tab = False
    reloaded = False

    if len(matches) > 1 and hasattr(cdp, 'close_target'):
        for tid, _ in matches[1:]:
            if tid:
                try:
                    await cdp.close_target(tid)
                    closed_duplicates += 1
                except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
                    pass
    elif len(matches) == 0 and hasattr(cdp, 'create_target'):
        await cdp.create_target('https://www.douyin.com/chat?isPopup=1')
        created_tab = True

    if force_reload and len(matches) >= 1 and hasattr(cdp, 'reload'):
        await cdp.reload(matches[0][1])
        reloaded = True

    healed = bool(closed_duplicates or created_tab or reloaded)
    return {
        'healed': healed,
        'chat_tabs_before': len(matches),
        'closed_duplicates': closed_duplicates,
        'created_tab': created_tab,
        'reloaded': reloaded,
    }


class ChromeDouyinBrowser:
    """Douyin recovery browser adapter backed by an existing dedicated Chrome CDP."""

    def __init__(self, cdp: CDPClient, *, expected_account: str, qr_wait_seconds: float = 0.8) -> None:
        cleaned = expected_account.strip()
        if not cleaned or len(cleaned) > 128:
            raise ValueError('Configure a non-empty expected Douyin account identifier')
        self._cdp = cdp
        self._expected_account = cleaned
        self._qr_wait_seconds = max(0.0, min(qr_wait_seconds, 5.0))
        self._active_target: str | CDPTargetRef | None = None

    async def _find_chat_target(self) -> str | CDPTargetRef | None:
        return resolve_douyin_chat_target(await self._cdp.list_targets())

    async def inspect(self) -> str:
        try:
            target = await self._find_chat_target()
            if not target:
                return 'unavailable'
            probe = await self._cdp.evaluate(target, _INSPECT_SCRIPT)
        except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
            return 'unavailable'

        if not isinstance(probe, dict):
            return 'unavailable'
        status = probe.get('status')
        if status == 'login_required':
            return 'login_required'
        if status != 'authenticated':
            return 'unavailable'
        accounts = probe.get('accounts')
        if not isinstance(accounts, list):
            return 'unavailable'
        normalized = [item.strip() for item in accounts if isinstance(item, str) and item.strip()]
        if not normalized:
            return 'unavailable'
        if self._expected_account in normalized:
            return 'ready'
        return 'account_mismatch'

    async def open_qr(self) -> str:
        target = await self._find_chat_target()
        if not target:
            raise RuntimeError('Douyin chat target unavailable')
        probe = await self._cdp.evaluate(target, _INSPECT_SCRIPT)
        if not isinstance(probe, dict) or probe.get('status') != 'login_required':
            raise RuntimeError('Refusing to capture QR outside confirmed login_required state')

        # 在点击触发二维码前先登记 _active_target，确保中途失败时 close_qr() 能关闭暴露的登录二维码
        self._active_target = target
        prepared = await self._cdp.evaluate(target, _PREPARE_QR_SCRIPT)
        clip = prepared.get('clip') if isinstance(prepared, dict) else None
        if not clip and isinstance(prepared, dict) and prepared.get('clicked'):
            if self._qr_wait_seconds > 0:
                await asyncio.sleep(self._qr_wait_seconds)
            clip = await self._cdp.evaluate(target, _FIND_QR_SCRIPT)
        if not isinstance(clip, dict):
            raise RuntimeError('Official login QR element not found')
        if not all(isinstance(clip.get(k), (int, float)) for k in ('x', 'y', 'width', 'height')):
            raise RuntimeError('Invalid QR bounding box')
        if clip['width'] <= 0 or clip['height'] <= 0 or clip['width'] > 600 or clip['height'] > 600:
            raise RuntimeError('QR bounding box out of bounds')

        raw_png = await self._cdp.capture_screenshot(target, {
            'x': float(clip['x']),
            'y': float(clip['y']),
            'width': float(clip['width']),
            'height': float(clip['height']),
            'scale': 1.0,
        })
        encoded = _normalize_qr_png(raw_png)
        return encoded

    async def close_qr(self) -> None:
        target, self._active_target = self._active_target, None
        if not target:
            return
        try:
            probe = await self._cdp.evaluate(target, _INSPECT_SCRIPT)
            # Only dismiss/reload if still on the unauthenticated login prompt.
            if isinstance(probe, dict) and probe.get('status') == 'login_required':
                dismissed = await self._cdp.evaluate(target, _DISMISS_QR_SCRIPT)
                if dismissed != 'switched':
                    await self._cdp.reload(target)
        except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
            pass
