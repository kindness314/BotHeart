"""Fedora AnyRouter daily check-in runner (Firefox BiDi persistent profile, Chrome CDP, or HTTP).

Design principles:
- Prefer reusing a persistent real browser profile on Fedora (Firefox WebDriver
  BiDi headless or Chrome CDP) so refresh tokens / session cookies persist
  across runs and minimize re-login frequency.
- Never attempt to solve, wait out, or bypass CAPTCHA/WAF/anti-bot challenges.
  If a challenge or sign-out is detected, fail closed and surface the exact
  status (`challenge_required` / `login_required`) for QQ notification.
- Persist daily check-in state atomically per local calendar day (Asia/Shanghai)
  so retries/restarts never spam duplicate sign-in requests.
- Never write cookies, tokens, or raw HTML into state files or logs.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows local tests
    fcntl = None

import aiohttp

from botheart.douyin_recovery_chrome import AiohttpCDPClient, CDPTargetRef, validate_loopback_cdp_url

DEFAULT_SITE = 'https://anyrouter.top'
DEFAULT_CHECKIN_PATH = '/api/user/checkin'
SHANGHAI_TZ = timezone(timedelta(hours=8))
VALID_STATUSES = frozenset({
    'checked_in',
    'already_checked_in',
    'login_required',
    'challenge_required',
    'unavailable',
    'error',
})
_SUCCESS_STATUSES = frozenset({'checked_in', 'already_checked_in'})
_QUOTA_PER_DOLLAR = 500_000.0
_CHALLENGE_HINTS = (
    'cf-challenge',
    'cloudflare',
    'turnstile',
    'captcha',
    'verify you are human',
    'acw_sc__v2',
    '人机验证',
    '安全验证',
)
_ALREADY_HINTS = ('已签到', '已经签到', 'already', 'duplicate', '重复签到', 'checked in')


def validate_site_origin(site: str) -> str:
    parsed = urlsplit(site.strip())
    if (
        parsed.scheme != 'https'
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ('', '/')
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError('AnyRouter site must be a clean https://host origin')
    host = f'[{parsed.hostname}]' if ':' in parsed.hostname else parsed.hostname
    port = f':{parsed.port}' if parsed.port else ''
    return f'https://{host}{port}'


def _format_quota(user_data: Any) -> str:
    if not isinstance(user_data, dict):
        return ''
    quota = user_data.get('quota')
    if isinstance(quota, (int, float)) and not isinstance(quota, bool) and quota >= 0:
        return f'当前余额约 ${quota / _QUOTA_PER_DOLLAR:.2f}'
    return ''


def _looks_like_challenge(status_code: int, content_type: str, body: str) -> bool:
    low = (body or '')[:4096].lower()
    if any(hint in low for hint in _CHALLENGE_HINTS):
        return True
    if 'text/html' in (content_type or '').lower() and status_code in (200, 403, 429, 503):
        if '<script' in low or 'challenge' in low or 'waf' in low:
            return True
    return False


def _classify_sign_in_payload(payload: dict[str, Any], user_data: Any = None) -> tuple[str, str]:
    success = payload.get('success')
    msg = str(payload.get('message') or '').strip()
    low_msg = msg.lower()
    quota_text = _format_quota(user_data)
    if success is True:
        if any(h in low_msg for h in _ALREADY_HINTS):
            return 'already_checked_in', msg or '今日已签到'
        return 'checked_in', msg or '今日签到成功'
    if any(h in low_msg for h in _ALREADY_HINTS):
        return 'already_checked_in', msg or '今日已签到'
    if any(k in low_msg for k in ('未登录', 'unauthorized', 'login', '无权访问', 'token', 'session')):
        return 'login_required', msg or '登录态已失效，请重新登录'
    if any(k in low_msg for k in ('captcha', '验证', 'challenge', '人机')):
        return 'challenge_required', msg or '触发验证挑战，需人工处理'
    return 'error', (msg[:160] if msg else f'签到未成功{("（" + quota_text + "）") if quota_text else ""}')


def _today_str(now: float | None = None) -> str:
    ts = time.time() if now is None else now
    return datetime.fromtimestamp(ts, SHANGHAI_TZ).date().isoformat()


def load_state(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink():
            return None
        raw = path.read_text(encoding='utf-8')
        data = json.loads(raw)
        if isinstance(data, dict) and data.get('status') in VALID_STATUSES:
            return data
    except (OSError, ValueError):
        pass
    return None


@contextlib.asynccontextmanager
async def _async_state_lock(path: Path | None):
    """异步安全文件锁：在线程池中阻塞获取/释放 flock，不卡住 asyncio 事件循环。"""
    if path is None or fcntl is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(os, 'chmod'):
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    lock_path = path.with_name(f'.{path.name}.lock')
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextlib.contextmanager
def _state_lock(path: Path | None):
    if path is None or fcntl is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(os, 'chmod'):
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    lock_path = path.with_name(f'.{path.name}.lock')
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def save_state(path: Path, record: dict[str, Any]) -> None:
    """Atomically persist check-in state without clobbering a same-day success with transient errors."""
    if path.is_symlink():
        raise ValueError('Refusing to overwrite symlink state file')
    existing = load_state(path)
    if (existing and existing.get('date') == record.get('date')
            and existing.get('status') in _SUCCESS_STATUSES
            and record.get('status') in ('unavailable', 'error')):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(os, 'chmod'):
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    payload = json.dumps(record, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.tmp.', dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        if hasattr(os, 'chmod'):
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        tmp.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _make_record(*, date_str: str, status: str, message: str, mode: str, site: str,
                 quota_text: str = '', now: float | None = None) -> dict[str, Any]:
    if status not in VALID_STATUSES:
        status = 'error'
    return {
        'date': date_str,
        'status': status,
        'message': message[:200],
        'quota_text': quota_text[:120],
        'checked_at': int(time.time() if now is None else now),
        'mode': mode,
        'site': site,
    }


def _build_browser_checkin_script(expected_origin: str, configured_api_user: str,
                                  checkin_path: str = DEFAULT_CHECKIN_PATH) -> str:
    safe_path = _validate_checkin_path(checkin_path.strip() or DEFAULT_CHECKIN_PATH)
    origin_json = json.dumps(expected_origin)
    api_user_json = json.dumps(configured_api_user.strip())
    checkin_json = json.dumps(safe_path)
    return f"""
(async () => {{
  const wait = ms => new Promise(r => setTimeout(r, ms));
  const expectedOrigin = {origin_json};
  if (location.origin !== expectedOrigin) {{
    return JSON.stringify({{ kind: 'wrong_origin' }});
  }}
  // Wait briefly for SPA hydration & normal auth refresh.
  for (let i = 0; i < 14; i++) {{
    if (location.pathname.includes('/sign-in') || location.pathname.includes('/login')) break;
    const txt = String((document.body && document.body.innerText) || '').trim();
    if (txt.length > 30) break;
    await wait(400);
  }}
  const pageText = String((document.body && document.body.innerText) || '').slice(0, 2000).toLowerCase();
  if (/verify you are human|cloudflare|turnstile|captcha|人机验证/.test(pageText)) {{
    return JSON.stringify({{ kind: 'challenge', httpStatus: 200, contentType: 'text/html', body: pageText.slice(0, 400) }});
  }}
  if (location.pathname.includes('/sign-in') || location.pathname.includes('/login')) {{
    return JSON.stringify({{ kind: 'self_failed', selfResp: {{ status: 401, contentType: 'application/json', json: {{ success: false, message: '登录态已失效，页面已跳转至登录页' }}, body: '' }} }});
  }}

  const parseResp = async resp => {{
    const contentType = String(resp.headers.get('content-type') || '');
    const text = await resp.text();
    let jsonBody = null;
    try {{ jsonBody = JSON.parse(text); }} catch (_) {{}}
    return {{
      status: resp.status,
      contentType,
      json: jsonBody,
      body: jsonBody ? '' : text.slice(0, 500),
    }};
  }};

  let apiUser = {api_user_json};
  if (!apiUser) {{
    try {{
      const rawUser = localStorage.getItem('user');
      if (rawUser) {{
        const parsed = JSON.parse(rawUser);
        if (parsed && parsed.id != null) apiUser = String(parsed.id).trim();
      }}
    }} catch (_) {{}}
  }}
  const headers = {{
    'Accept': 'application/json, text/plain, */*',
    'X-Requested-With': 'XMLHttpRequest',
  }};
  if (/^\\d{{1,12}}$/.test(apiUser)) {{
    headers['New-Api-User'] = apiUser;
  }}

  // Try normal token refresh if this New-API version uses refresh cookies.
  try {{
    const refResp = await parseResp(await fetch('/api/user/auth/refresh', {{
      method: 'POST',
      credentials: 'include',
      headers,
    }}));
    if (refResp.status === 200 && refResp.json && refResp.json.data && refResp.json.data.access_token) {{
      headers['Authorization'] = 'Bearer ' + String(refResp.json.data.access_token);
    }}
  }} catch (_) {{}}

  const selfResp = await parseResp(await fetch('/api/user/self', {{
    method: 'GET',
    credentials: 'include',
    headers,
  }}));
  if (selfResp.status !== 200 || !selfResp.json || selfResp.json.success !== true) {{
    return JSON.stringify({{ kind: 'self_failed', selfResp }});
  }}
  const userData = selfResp.json.data || {{}};
  if (!headers['New-Api-User'] && userData && userData.id != null) {{
    headers['New-Api-User'] = String(userData.id);
  }}

  const primaryPath = {checkin_json};
  let signResp = await parseResp(await fetch(primaryPath, {{
    method: 'POST',
    credentials: 'include',
    headers: {{ ...headers, 'Content-Type': 'application/json' }},
    body: '{{}}',
  }}));
  if (signResp.status === 404 && primaryPath !== '/api/user/sign_in') {{
    signResp = await parseResp(await fetch('/api/user/sign_in', {{
      method: 'POST',
      credentials: 'include',
      headers: {{ ...headers, 'Content-Type': 'application/json' }},
      body: '{{}}',
    }}));
  }}

  let refreshedUser = userData;
  if (signResp.status === 200 && signResp.json && signResp.json.success === true) {{
    try {{
      const afterResp = await parseResp(await fetch('/api/user/self', {{
        method: 'GET',
        credentials: 'include',
        headers,
      }}));
      if (afterResp.status === 200 && afterResp.json && afterResp.json.success === true && afterResp.json.data) {{
        refreshedUser = afterResp.json.data;
      }}
    }} catch (_) {{}}
  }}
  return JSON.stringify({{ kind: 'result', user: {{ quota: refreshedUser.quota }}, signResp }});
}})()
"""


class AsyncCDPClient(Protocol):
    async def list_targets(self) -> list[dict[str, Any]]: ...
    async def evaluate_async(self, target: str | CDPTargetRef, expression: str) -> Any: ...


class LoopbackAnyRouterCDP:
    """Loopback-only CDP client supporting direct Chrome CDP and omp-browser-relay."""

    def __init__(self, cdp_url: str, *, timeout: float = 30.0) -> None:
        self._client = AiohttpCDPClient(cdp_url, timeout=timeout)

    async def list_targets(self) -> list[dict[str, Any]]:
        return await self._client.list_targets()

    async def evaluate_async(self, target: str | CDPTargetRef, expression: str) -> Any:
        return await self._client.evaluate(target, expression, await_promise=True)

    async def create_target(self, url: str) -> CDPTargetRef:
        return await self._client.create_target(url)

    async def navigate(self, target: str | CDPTargetRef, url: str) -> None:
        await self._client.navigate(target, url)

    async def click_point(self, target: str | CDPTargetRef, x: float, y: float) -> None:
        await self._client.click_point(target, x, y)

    async def clear_and_type(self, target: str | CDPTargetRef, x: float, y: float, text: str) -> None:
        await self._client.clear_and_type(target, x, y, text)


def _build_observe_ui_script(expected_origin: str) -> str:
    origin_json = json.dumps(expected_origin)
    return f"""
(() => {{
  const expectedOrigin = {origin_json};
  const visible = el => {{
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') <= 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  }};
  const centerOf = el => {{
    const r = el.getBoundingClientRect();
    return {{ x: Math.round((r.left + r.width / 2) * 10) / 10, y: Math.round((r.top + r.height / 2) * 10) / 10 }};
  }};
  const isDisabled = el => Boolean(
    el.disabled || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true'
  );
  const norm = s => String(s || '').replace(/\\s+/g, ' ').trim();

  if (location.origin !== expectedOrigin) {{
    return JSON.stringify({{ wrongOrigin: true, pathname: String(location.pathname || '') }});
  }}

  const bodyText = String((document.body && document.body.innerText) || '');
  const lowBody = bodyText.slice(0, 4000).toLowerCase();
  const hasChallengeIframe = Array.from(document.querySelectorAll('iframe')).some(f => {{
    if (!visible(f)) return false;
    const src = String(f.getAttribute('src') || '').toLowerCase();
    const title = String(f.getAttribute('title') || '').toLowerCase();
    return /turnstile|recaptcha|hcaptcha|captcha|challenge|cloudflare/.test(src + ' ' + title);
  }});
  const hasChallenge = hasChallengeIframe
    || /verify you are human|cloudflare|turnstile|captcha|acw_sc__v2|人机验证|安全验证/.test(lowBody);

  const pathname = String(location.pathname || '');
  const userInput = Array.from(document.querySelectorAll('input[name="username"], input[name="email"], input[type="email"], input[type="text"]'))
    .find(el => visible(el) && (/username|email|账号|用户名|邮箱/i.test((el.name || '') + ' ' + (el.placeholder || '') + ' ' + (el.id || ''))));
  const passInput = Array.from(document.querySelectorAll('input[name="password"], input[type="password"]')).find(visible);
  const submitBtn = Array.from(document.querySelectorAll('button[type="submit"], button'))
    .find(el => visible(el) && (el.getAttribute('type') === 'submit' || /^(登录|sign in|log in)$/i.test(norm(el.innerText || el.textContent))));
  const isLoginPage = pathname.includes('/sign-in') || pathname.includes('/login') || Boolean(userInput && passInput);

  let loginForm = null;
  if (isLoginPage && userInput && passInput && submitBtn) {{
    const errNode = Array.from(document.querySelectorAll('[role="alert"], [data-sonner-toast]'))
      .find(el => visible(el) && norm(el.innerText || el.textContent).length > 0);
    loginForm = {{
      userPoint: centerOf(userInput),
      passPoint: centerOf(passInput),
      submitPoint: centerOf(submitBtn),
      errorText: errNode ? norm(errNode.innerText || errNode.textContent).slice(0, 120) : '',
    }};
  }}

  let profileNav = null;
  if (!isLoginPage) {{
    const navCandidates = Array.from(document.querySelectorAll('a, button, [role="menuitem"], [role="link"], [role="tab"], nav li, aside li, aside div, aside span'))
      .filter(visible)
      .filter(el => {{
        const t = norm(el.innerText || el.textContent);
        const href = String(el.getAttribute('href') || '').toLowerCase();
        if (t.length > 24) return false;
        return /^(个人资料|资料|profile|personal)$/i.test(t)
          || (/profile|personal/.test(href) && (t === '' || /个人资料|profile|personal/i.test(t)));
      }});
    navCandidates.sort((a, b) => (a.childElementCount - b.childElementCount) || (norm(a.innerText).length - norm(b.innerText).length));
    if (navCandidates.length > 0) {{
      const chosen = navCandidates[0];
      profileNav = {{
        ...centerOf(chosen),
        href: String(chosen.getAttribute('href') || ''),
        text: norm(chosen.innerText || chosen.textContent).slice(0, 32),
      }};
    }}
  }}

  let checkinBtn = null;
  let alreadyCheckedIn = false;
  if (!isLoginPage) {{
    const btnCandidates = Array.from(document.querySelectorAll('button, [role="button"], a'))
      .filter(visible)
      .filter(el => {{
        const t = norm(el.innerText || el.textContent);
        if (!t || t.length > 32) return false;
        if (/签到记录|签到历史|规则|说明/.test(t)) return false;
        return /^(立即签到|每日签到|点击签到|今日签到|签到|去签到|check\\s*in|daily\\s*check\\s*in)$/i.test(t);
      }});
    btnCandidates.sort((a, b) => (a.childElementCount - b.childElementCount) || (norm(a.innerText).length - norm(b.innerText).length));
    if (btnCandidates.length > 0) {{
      const chosen = btnCandidates[0];
      const r0 = chosen.getBoundingClientRect();
      if (r0.top < 0 || r0.bottom > window.innerHeight) {{
        chosen.scrollIntoView({{ block: 'center', inline: 'center' }});
      }}
      checkinBtn = {{
        ...centerOf(chosen),
        text: norm(chosen.innerText || chosen.textContent).slice(0, 32),
        disabled: isDisabled(chosen),
      }};
    }}

    const doneBtn = Array.from(document.querySelectorAll('button, [role="button"], span, div, p, [role="status"], [role="alert"], [data-sonner-toast]'))
      .filter(visible)
      .find(el => {{
        if (el.childElementCount > 2) return false;
        const t = norm(el.innerText || el.textContent);
        if (!t || t.length > 40) return false;
        if (/请勿重复签到|每天仅一次|每日仅可签到一次/.test(t)) return false;
        return /^(今日已签到|今天已签到|已签到|already checked in|checked in today)$/i.test(t);
      }});
    if (doneBtn && (!checkinBtn || checkinBtn.disabled)) {{
      alreadyCheckedIn = true;
    }}
  }}

  const toastNode = Array.from(document.querySelectorAll('[data-sonner-toast], [role="alert"], [role="status"], [class*="toast"], .semi-toast, .ant-message'))
    .filter(visible)
    .map(el => norm(el.innerText || el.textContent))
    .find(t => t.length > 0 && t.length <= 160 && !/请勿重复签到|每天仅一次/.test(t));

  let quota = null;
  try {{
    const rawUser = localStorage.getItem('user');
    if (rawUser) {{
      const parsed = JSON.parse(rawUser);
      if (parsed && typeof parsed.quota === 'number') quota = parsed.quota;
    }}
  }} catch (_) {{}}

  let quotaDisplay = '';
  const dollarMatch = bodyText.match(/(?:当前余额|剩余额度|可用余额|余额|Quota|Balance)[^\\n$¥]{{0,20}}(?:\\n[^\\n$¥]{{0,16}})?(\\$\\s*[\\d,]+(?:\\.\\d{{1,4}})?)/i);
  if (dollarMatch && dollarMatch[1]) {{
    quotaDisplay = '当前余额约 ' + dollarMatch[1].replace(/\\s+/g, '');
  }}

  return JSON.stringify({{
    wrongOrigin: false,
    pathname,
    readyState: String(document.readyState || ''),
    bodyLen: bodyText.trim().length,
    hasChallenge,
    isLoginPage,
    loginForm,
    profileNav,
    checkinBtn,
    alreadyCheckedIn,
    toastText: toastNode ? toastNode.slice(0, 120) : '',
    quota,
    quotaDisplay,
  }});
}})()
"""


def _parse_json_dict(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, dict) else None


async def _observe_ui(cdp: Any, target: str | CDPTargetRef, origin: str) -> dict[str, Any] | None:
    raw = await cdp.evaluate_async(target, _build_observe_ui_script(origin))
    return _parse_json_dict(raw)


async def _wait_for_ui(
    cdp: Any,
    target: str | CDPTargetRef,
    origin: str,
    predicate,
    *,
    max_polls: int = 24,
    poll_interval: float = 0.5,
) -> dict[str, Any] | None:
    last: dict[str, Any] | None = None
    for idx in range(max(1, max_polls)):
        last = await _observe_ui(cdp, target, origin)
        if last is not None and predicate(last):
            return last
        if idx + 1 < max_polls and poll_interval > 0:
            await asyncio.sleep(poll_interval)
    return last


def _extract_quota_text(obs: dict[str, Any] | None) -> str:
    if not isinstance(obs, dict):
        return ''
    if obs.get('quotaDisplay'):
        return str(obs['quotaDisplay'])[:120]
    quota = obs.get('quota')
    if isinstance(quota, (int, float)) and not isinstance(quota, bool) and quota >= 0:
        return _format_quota({'quota': quota})
    return ''


async def _perform_ui_login(
    cdp: Any,
    target: str | CDPTargetRef,
    origin: str,
    username: str,
    password: str,
    *,
    poll_interval: float = 0.5,
) -> tuple[str, str, dict[str, Any] | None]:
    """Perform a single real-UI form login when on /sign-in, never bypassing challenges."""
    obs = await _wait_for_ui(
        cdp, target, origin,
        lambda d: bool(d.get('hasChallenge') or not d.get('isLoginPage') or d.get('loginForm')),
        max_polls=20, poll_interval=poll_interval,
    )
    if not obs:
        return 'unavailable', '无法读取 AnyRouter 登录页面状态', None
    if obs.get('hasChallenge'):
        return 'challenge_required', '登录页触发人机/安全验证，需人工在 Fedora 浏览器处理', obs
    if not obs.get('isLoginPage'):
        return 'ready', 'AnyRouter 已处于登录状态', obs
    form = obs.get('loginForm')
    if not isinstance(form, dict):
        return 'login_required', '未识别到 AnyRouter 用户名/密码登录表单，请人工登录', obs

    up = form.get('userPoint') or {}
    pp = form.get('passPoint') or {}
    sp = form.get('submitPoint') or {}
    if not all(isinstance(pt.get('x'), (int, float)) and isinstance(pt.get('y'), (int, float)) for pt in (up, pp, sp)):
        return 'login_required', '登录表单控件坐标异常，请人工登录', obs

    await cdp.clear_and_type(target, float(up['x']), float(up['y']), username)
    await cdp.clear_and_type(target, float(pp['x']), float(pp['y']), password)
    await cdp.click_point(target, float(sp['x']), float(sp['y']))

    after = await _wait_for_ui(
        cdp, target, origin,
        lambda d: bool(
            d.get('hasChallenge')
            or (not d.get('isLoginPage') and int(d.get('bodyLen') or 0) > 10)
            or (isinstance(d.get('loginForm'), dict) and bool(d['loginForm'].get('errorText')))
            or bool(d.get('toastText'))
        ),
        max_polls=24, poll_interval=poll_interval,
    )
    if not after:
        return 'unavailable', '提交登录后未能读取页面状态', None
    if after.get('hasChallenge'):
        return 'challenge_required', '登录后触发人机/安全验证，需人工在 Fedora 浏览器处理', after
    if not after.get('isLoginPage'):
        return 'ready', 'AnyRouter 自动重登成功', after

    err = ''
    if isinstance(after.get('loginForm'), dict) and after['loginForm'].get('errorText'):
        err = str(after['loginForm']['errorText'])
    elif after.get('toastText'):
        err = str(after['toastText'])
    if err and any(k in err.lower() for k in ('captcha', 'turnstile', '验证', 'challenge', '2fa', 'totp')):
        return 'challenge_required', f'登录需要额外验证：{err[:120]}', after
    detail = f'（{err[:120]}）' if err else ''
    return 'invalid_credentials', f'AnyRouter 自动重登失败{detail}', after


def _resolve_anyrouter_target(targets: list[dict[str, Any]], origin: str) -> str | CDPTargetRef | None:
    for t in targets:
        if not isinstance(t, dict) or t.get('type') != 'page':
            continue
        parsed = urlsplit(str(t.get('url') or ''))
        if parsed.scheme != 'https' or f'https://{parsed.netloc}' != origin:
            continue
        direct_ws = t.get('webSocketDebuggerUrl')
        if isinstance(direct_ws, str) and direct_ws:
            return direct_ws
        browser_ws = t.get('_browserWsUrl')
        target_id = t.get('id')
        if isinstance(browser_ws, str) and browser_ws and isinstance(target_id, str) and target_id:
            return CDPTargetRef(ws_url=browser_ws, target_id=target_id)
    return None


def _build_browser_status_script(expected_origin: str, configured_api_user: str) -> str:
    origin_json = json.dumps(expected_origin)
    api_user_json = json.dumps(configured_api_user.strip())
    return f"""
(async () => {{
  const expectedOrigin = {origin_json};
  if (location.origin !== expectedOrigin) {{
    return JSON.stringify({{ kind: 'wrong_origin' }});
  }}
  const pageText = String((document.body && document.body.innerText) || '').slice(0, 2000).toLowerCase();
  if (/verify you are human|cloudflare|turnstile|captcha|人机验证/.test(pageText)) {{
    return JSON.stringify({{ kind: 'challenge' }});
  }}
  const parseResp = async resp => {{
    const contentType = String(resp.headers.get('content-type') || '');
    const text = await resp.text();
    let jsonBody = null;
    try {{ jsonBody = JSON.parse(text); }} catch (_) {{}}
    return {{ status: resp.status, contentType, json: jsonBody, body: jsonBody ? '' : text.slice(0, 500) }};
  }};
  let apiUser = {api_user_json};
  if (!apiUser) {{
    try {{
      const rawUser = localStorage.getItem('user');
      if (rawUser) {{
        const parsed = JSON.parse(rawUser);
        if (parsed && parsed.id != null) apiUser = String(parsed.id).trim();
      }}
    }} catch (_) {{}}
  }}
  const headers = {{ 'Accept': 'application/json, text/plain, */*', 'X-Requested-With': 'XMLHttpRequest' }};
  if (/^\\d{{1,12}}$/.test(apiUser)) headers['New-Api-User'] = apiUser;
  try {{
    const refResp = await parseResp(await fetch('/api/user/auth/refresh', {{ method: 'POST', credentials: 'include', headers }}));
    if (refResp.status === 200 && refResp.json && refResp.json.data && refResp.json.data.access_token) {{
      headers['Authorization'] = 'Bearer ' + String(refResp.json.data.access_token);
    }}
  }} catch (_) {{}}
  const selfResp = await parseResp(await fetch('/api/user/self', {{ method: 'GET', credentials: 'include', headers }}));
  if (selfResp.status !== 200 || !selfResp.json || selfResp.json.success !== true) {{
    return JSON.stringify({{ kind: 'self_failed', selfResp }});
  }}
  const userData = selfResp.json.data || {{}};
  return JSON.stringify({{ kind: 'ready', user: {{ quota: userData.quota }} }});
}})()
"""


def _build_browser_password_login_script(expected_origin: str, username: str, password: str) -> str:
    origin_json = json.dumps(expected_origin)
    user_json = json.dumps(username)
    pass_json = json.dumps(password)
    return f"""
(async () => {{
  const expectedOrigin = {origin_json};
  if (location.origin !== expectedOrigin) {{
    return JSON.stringify({{ kind: 'wrong_origin' }});
  }}
  const pageText = String((document.body && document.body.innerText) || '').slice(0, 2000).toLowerCase();
  if (/verify you are human|cloudflare|turnstile|captcha|人机验证/.test(pageText)) {{
    return JSON.stringify({{ kind: 'challenge' }});
  }}
  const parseResp = async resp => {{
    const contentType = String(resp.headers.get('content-type') || '');
    const text = await resp.text();
    let jsonBody = null;
    try {{ jsonBody = JSON.parse(text); }} catch (_) {{}}
    return {{ status: resp.status, contentType, json: jsonBody, body: jsonBody ? '' : text.slice(0, 500) }};
  }};
  const loginResp = await parseResp(await fetch('/api/user/login', {{
    method: 'POST',
    credentials: 'include',
    headers: {{
      'Accept': 'application/json, text/plain, */*',
      'Content-Type': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    }},
    body: JSON.stringify({{ username: {user_json}, password: {pass_json} }}),
  }}));
  if (loginResp.status !== 200 || !loginResp.json || loginResp.json.success !== true) {{
    return JSON.stringify({{ kind: 'login_failed', loginResp }});
  }}
  const data = loginResp.json.data || {{}};
  try {{
    if (data && data.id != null) localStorage.setItem('user', JSON.stringify(data));
  }} catch (_) {{}}
  const headers = {{ 'Accept': 'application/json, text/plain, */*', 'X-Requested-With': 'XMLHttpRequest' }};
  if (data && data.id != null) headers['New-Api-User'] = String(data.id);
  if (data && data.access_token) headers['Authorization'] = 'Bearer ' + String(data.access_token);
  const selfResp = await parseResp(await fetch('/api/user/self', {{ method: 'GET', credentials: 'include', headers }}));
  if (selfResp.status !== 200 || !selfResp.json || selfResp.json.success !== true) {{
    return JSON.stringify({{ kind: 'self_failed', selfResp }});
  }}
  const userData = selfResp.json.data || data;
  try {{
    if (location.pathname.includes('/sign-in') || location.pathname.includes('/login')) {{
      location.assign('/dashboard');
    }}
  }} catch (_) {{}}
  return JSON.stringify({{ kind: 'ready', user: {{ quota: userData.quota }} }});
}})()
"""


async def inspect_cdp_login_state(
    cdp: AsyncCDPClient,
    *,
    site: str = DEFAULT_SITE,
    api_user: str = '',
) -> dict[str, Any]:
    """Read-only check of whether AnyRouter Chrome tab is authenticated."""
    origin = validate_site_origin(site)
    try:
        target = _resolve_anyrouter_target(await cdp.list_targets(), origin)
        if not target:
            return {'state': 'unavailable', 'message': f'Fedora Chrome 中未找到 {origin} 标签页'}
        if hasattr(cdp, 'click_point') and hasattr(cdp, 'navigate'):
            obs = await _observe_ui(cdp, target, origin)
            if not obs or obs.get('wrongOrigin'):
                return {'state': 'unavailable', 'message': '无法确认 AnyRouter 登录状态'}
            if obs.get('hasChallenge'):
                return {'state': 'challenge_required', 'message': '触发人机验证，需在 Fedora 浏览器人工处理'}
            if obs.get('isLoginPage'):
                return {'state': 'login_required', 'message': 'AnyRouter 会话未登录，请重新登录'}
            if int(obs.get('bodyLen') or 0) > 10:
                return {'state': 'ready', 'message': 'AnyRouter 已登录', 'quota_text': _extract_quota_text(obs)}
            return {'state': 'unavailable', 'message': 'AnyRouter 页面尚未加载完成'}
        raw = await cdp.evaluate_async(target, _build_browser_status_script(origin, api_user))
    except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
        return {'state': 'unavailable', 'message': '无法连接 Fedora AnyRouter 浏览器'}

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if not isinstance(raw, dict):
        return {'state': 'unavailable', 'message': 'AnyRouter 状态检查返回异常'}
    if raw.get('kind') == 'ready':
        quota = _format_quota(raw.get('user'))
        return {'state': 'ready', 'message': 'AnyRouter 已登录', 'quota_text': quota}
    if raw.get('kind') == 'challenge':
        return {'state': 'challenge_required', 'message': '触发人机验证，需在 Fedora 浏览器人工处理'}
    if raw.get('kind') == 'self_failed':
        st, msg = _evaluate_http_exchange(raw.get('selfResp') or {}, step='self')
        return {'state': st, 'message': msg}
    return {'state': 'unavailable', 'message': '无法确认 AnyRouter 登录状态'}


async def remote_cdp_password_login(
    cdp: AsyncCDPClient,
    *,
    username: str,
    password: str,
    site: str = DEFAULT_SITE,
) -> dict[str, Any]:
    """Submit a one-shot username/password login inside Fedora's AnyRouter Chrome tab.

    Credentials are never written to disk or logs.
    """
    origin = validate_site_origin(site)
    user_clean = username.strip()
    if not user_clean or len(user_clean) > 128 or not password or len(password) > 256:
        return {'state': 'invalid_credentials', 'message': '请输入有效的账号和密码'}
    try:
        target = _resolve_anyrouter_target(await cdp.list_targets(), origin)
        if not target and hasattr(cdp, 'create_target'):
            target = await cdp.create_target(f'{origin}/sign-in')
        if not target:
            return {'state': 'unavailable', 'message': f'Fedora Chrome 中未找到 {origin} 标签页'}
        if hasattr(cdp, 'clear_and_type') and hasattr(cdp, 'click_point') and hasattr(cdp, 'navigate'):
            obs = await _observe_ui(cdp, target, origin)
            if obs and not obs.get('wrongOrigin') and not obs.get('isLoginPage') and not obs.get('hasChallenge') and int(obs.get('bodyLen') or 0) > 10:
                return {'state': 'ready', 'message': 'AnyRouter 已登录', 'quota_text': _extract_quota_text(obs)}
            if not obs or not obs.get('isLoginPage'):
                await cdp.navigate(target, f'{origin}/sign-in?redirect=%2Fdashboard')
            state, msg, after = await _perform_ui_login(cdp, target, origin, user_clean, password)
            return {'state': state, 'message': msg, 'quota_text': _extract_quota_text(after)}
        # Refuse to submit credentials if the session is already authenticated.
        current = await inspect_cdp_login_state(cdp, site=origin)
        if current.get('state') == 'ready':
            return current
        raw = await cdp.evaluate_async(target, _build_browser_password_login_script(origin, user_clean, password))
    except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
        return {'state': 'unavailable', 'message': '无法连接 Fedora AnyRouter 浏览器'}
    finally:
        password = ''

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if not isinstance(raw, dict):
        return {'state': 'error', 'message': '登录响应异常'}
    kind = raw.get('kind')
    if kind == 'ready':
        return {'state': 'ready', 'message': 'AnyRouter 登录成功', 'quota_text': _format_quota(raw.get('user'))}
    if kind == 'challenge':
        return {'state': 'challenge_required', 'message': '触发人机验证，需在 Fedora 浏览器人工处理'}
    if kind == 'login_failed':
        lr = raw.get('loginResp') or {}
        if _looks_like_challenge(int(lr.get('status') or 0), str(lr.get('contentType') or ''), str(lr.get('body') or '')):
            return {'state': 'challenge_required', 'message': '触发站点验证挑战，需人工处理'}
        payload = lr.get('json') if isinstance(lr.get('json'), dict) else {}
        msg = str(payload.get('message') or '').strip()
        if any(k in msg.lower() for k in ('turnstile', 'captcha', '验证', '2fa', 'totp')):
            return {'state': 'challenge_required', 'message': msg or '需要额外验证，请在 Fedora 浏览器完成'}
        return {'state': 'invalid_credentials', 'message': msg[:160] or '账号或密码不正确'}
    if kind == 'self_failed':
        st, msg = _evaluate_http_exchange(raw.get('selfResp') or {}, step='self')
        return {'state': st, 'message': msg}
    return {'state': 'unavailable', 'message': '无法确认登录结果'}


def _evaluate_http_exchange(resp: dict[str, Any], *, step: str, user_data: Any = None) -> tuple[str, str]:
    status_code = int(resp.get('status') or 0)
    content_type = str(resp.get('contentType') or '')
    body = str(resp.get('body') or '')
    payload = resp.get('json')
    if _looks_like_challenge(status_code, content_type, body):
        return 'challenge_required', '触发站点验证/WAF 挑战，需人工在 Fedora 浏览器处理'
    if status_code in (401, 403):
        if isinstance(payload, dict) and payload.get('message'):
            msg = str(payload['message'])
            if any(k in msg.lower() for k in ('captcha', '验证', 'challenge')):
                return 'challenge_required', msg
        return 'login_required', 'AnyRouter 登录态已失效（HTTP 401/403），请在 Fedora 浏览器重新登录'
    if not isinstance(payload, dict):
        if status_code in (301, 302, 303, 307, 308):
            return 'login_required', 'AnyRouter 重定向至登录页，请重新登录'
        return 'error', f'AnyRouter {step} 返回非 JSON 响应（HTTP {status_code}）'
    if step == 'self':
        msg = str(payload.get('message') or '').strip()
        return 'login_required', msg or 'AnyRouter 会话未登录，请重新登录'
    return _classify_sign_in_payload(payload, user_data=user_data)


def _interpret_browser_result(raw: Any, *, today: str, mode: str, origin: str, now: float | None) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if not isinstance(raw, dict):
        return _make_record(
            date_str=today, status='error',
            message='AnyRouter 页面返回异常结果',
            mode=mode, site=origin, now=now,
        )
    if raw.get('kind') == 'wrong_origin':
        return _make_record(
            date_str=today, status='unavailable',
            message='目标标签页已跳转离开 AnyRouter 域名',
            mode=mode, site=origin, now=now,
        )
    if raw.get('kind') == 'challenge':
        return _make_record(
            date_str=today, status='challenge_required',
            message='页面触发人机/安全验证，需人工在 Fedora 浏览器完成',
            mode=mode, site=origin, now=now,
        )
    if raw.get('kind') == 'self_failed':
        status, msg = _evaluate_http_exchange(raw.get('selfResp') or {}, step='self')
        return _make_record(date_str=today, status=status, message=msg, mode=mode, site=origin, now=now)
    if raw.get('kind') == 'result':
        user = raw.get('user') if isinstance(raw.get('user'), dict) else {}
        status, msg = _evaluate_http_exchange(raw.get('signResp') or {}, step='sign_in', user_data=user)
        return _make_record(
            date_str=today, status=status, message=msg,
            quota_text=_format_quota(user), mode=mode, site=origin, now=now,
        )
    return _make_record(
        date_str=today, status='error',
        message='AnyRouter 页面状态未知',
        mode=mode, site=origin, now=now,
    )


@dataclass
class AnyRouterCDPConfig:
    cdp_url: str = 'http://127.0.0.1:9223'
    site: str = DEFAULT_SITE
    api_user: str = ''


async def run_cdp_checkin(
    cdp: AsyncCDPClient,
    *,
    site: str = DEFAULT_SITE,
    api_user: str = '',
    checkin_path: str = DEFAULT_CHECKIN_PATH,
    username: str = '',
    password: str = '',
    state_file: Path | None = None,
    force: bool = False,
    now: float | None = None,
    poll_interval: float = 0.5,
) -> dict[str, Any]:
    async with _async_state_lock(state_file):
        return await _run_cdp_checkin_locked(
            cdp, site=site, api_user=api_user, checkin_path=checkin_path,
            username=username, password=password,
            state_file=state_file, force=force, now=now,
            poll_interval=poll_interval,
        )


async def _run_cdp_ui_checkin(
    cdp: Any,
    target: str | CDPTargetRef,
    *,
    origin: str,
    today: str,
    username: str = '',
    password: str = '',
    now: float | None = None,
    poll_interval: float = 0.5,
    created_fresh: bool = False,
) -> dict[str, Any]:
    """Drive the real AnyRouter UI via omp-browser-relay / CDP (no raw fetch bypass)."""
    try:
        if not created_fresh:
            await cdp.navigate(target, f'{origin}/profile')

        obs = await _wait_for_ui(
            cdp, target, origin,
            lambda d: bool(
                d.get('hasChallenge')
                or d.get('loginForm')
                or d.get('profileNav')
                or d.get('checkinBtn')
                or d.get('alreadyCheckedIn')
                or (d.get('readyState') == 'complete' and int(d.get('bodyLen') or 0) > 20)
            ),
            max_polls=24, poll_interval=poll_interval,
        )
        if not obs:
            return _make_record(date_str=today, status='unavailable', message='无法读取 AnyRouter 页面状态', mode='cdp', site=origin, now=now)
        if obs.get('wrongOrigin'):
            return _make_record(date_str=today, status='unavailable', message='目标标签页已跳转离开 AnyRouter 域名', mode='cdp', site=origin, now=now)
        if obs.get('hasChallenge'):
            return _make_record(date_str=today, status='challenge_required', message='页面触发人机/安全验证，需人工在 Fedora 浏览器完成', mode='cdp', site=origin, now=now)

        if obs.get('isLoginPage'):
            user_clean = username.strip()
            if not user_clean or not password:
                return _make_record(
                    date_str=today, status='login_required',
                    message='AnyRouter 会话已失效，请在 Fedora 配置自动重登环境变量或人工登录',
                    mode='cdp', site=origin, now=now,
                )
            login_state, login_msg, after_login = await _perform_ui_login(
                cdp, target, origin, user_clean, password, poll_interval=poll_interval,
            )
            if login_state != 'ready':
                mapped = 'challenge_required' if login_state == 'challenge_required' else (
                    'unavailable' if login_state == 'unavailable' else 'login_required'
                )
                return _make_record(date_str=today, status=mapped, message=login_msg, mode='cdp', site=origin, now=now)
            obs = await _wait_for_ui(
                cdp, target, origin,
                lambda d: bool(d.get('hasChallenge') or d.get('profileNav') or d.get('checkinBtn') or d.get('alreadyCheckedIn')),
                max_polls=20, poll_interval=poll_interval,
            ) or after_login or {}

        if obs.get('hasChallenge'):
            return _make_record(date_str=today, status='challenge_required', message='页面触发人机/安全验证，需人工在 Fedora 浏览器完成', mode='cdp', site=origin, now=now)
        if obs.get('isLoginPage'):
            return _make_record(date_str=today, status='login_required', message='AnyRouter 登录态未保持，请核对账号或人工登录', mode='cdp', site=origin, now=now)

        if not obs.get('checkinBtn') and not obs.get('alreadyCheckedIn') and isinstance(obs.get('profileNav'), dict):
            nav = obs['profileNav']
            await cdp.click_point(target, float(nav['x']), float(nav['y']))
            obs = await _wait_for_ui(
                cdp, target, origin,
                lambda d: bool(
                    d.get('hasChallenge')
                    or d.get('isLoginPage')
                    or d.get('checkinBtn')
                    or d.get('alreadyCheckedIn')
                ),
                max_polls=16, poll_interval=poll_interval,
            ) or obs

        if obs.get('hasChallenge'):
            return _make_record(date_str=today, status='challenge_required', message='进入个人资料页触发人机/安全验证，需人工处理', mode='cdp', site=origin, now=now)
        if obs.get('isLoginPage'):
            return _make_record(date_str=today, status='login_required', message='进入个人资料页时登录态失效，请重新登录', mode='cdp', site=origin, now=now)

        quota_text = _extract_quota_text(obs)
        if obs.get('alreadyCheckedIn'):
            return _make_record(
                date_str=today, status='already_checked_in',
                message='今日已签到', quota_text=quota_text, mode='cdp', site=origin, now=now,
            )

        btn = obs.get('checkinBtn')
        if isinstance(btn, dict) and not btn.get('disabled'):
            await cdp.click_point(target, float(btn['x']), float(btn['y']))
            after = await _wait_for_ui(
                cdp, target, origin,
                lambda d: bool(
                    d.get('hasChallenge')
                    or d.get('isLoginPage')
                    or d.get('alreadyCheckedIn')
                    or (isinstance(d.get('checkinBtn'), dict) and d['checkinBtn'].get('disabled'))
                    or any(h in str(d.get('toastText') or '').lower() for h in ('签到成功', '已签到', '重复签到', 'already', 'checked in', '奖励', '获得'))
                ),
                max_polls=16, poll_interval=poll_interval,
            )
            if not after:
                return _make_record(date_str=today, status='error', message='已点击签到按钮，但未能确认页面结果', mode='cdp', site=origin, now=now)
            if after.get('hasChallenge'):
                return _make_record(date_str=today, status='challenge_required', message='点击签到后触发人机/安全验证，需人工处理', mode='cdp', site=origin, now=now)
            if after.get('isLoginPage'):
                return _make_record(date_str=today, status='login_required', message='点击签到后会话失效，请重新登录', mode='cdp', site=origin, now=now)

            toast = str(after.get('toastText') or '').strip()
            low_toast = toast.lower()
            quota_after = _extract_quota_text(after) or quota_text
            if any(h in low_toast for h in _ALREADY_HINTS):
                return _make_record(
                    date_str=today, status='already_checked_in',
                    message=toast or '今日已签到', quota_text=quota_after, mode='cdp', site=origin, now=now,
                )
            if (after.get('alreadyCheckedIn')
                    or (isinstance(after.get('checkinBtn'), dict) and after['checkinBtn'].get('disabled'))
                    or any(h in low_toast for h in ('签到成功', '奖励', '获得', 'success'))):
                return _make_record(
                    date_str=today, status='checked_in',
                    message=toast or '今日签到成功', quota_text=quota_after, mode='cdp', site=origin, now=now,
                )
            detail = f'（{toast[:100]}）' if toast else ''
            return _make_record(
                date_str=today, status='error',
                message=f'已点击签到按钮，但页面未确认签到成功{detail}',
                quota_text=quota_after, mode='cdp', site=origin, now=now,
            )

        path_hint = str(obs.get('pathname') or '')[:64]
        return _make_record(
            date_str=today, status='error',
            message=f'未在页面中找到可点击的签到按钮（当前路径：{path_hint or "/"}）',
            quota_text=quota_text, mode='cdp', site=origin, now=now,
        )
    except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
        return _make_record(
            date_str=today, status='unavailable',
            message='执行 AnyRouter 页面签到失败（浏览器通信中断）',
            mode='cdp', site=origin, now=now,
        )
    finally:
        password = ''


async def _run_cdp_checkin_locked(
    cdp: AsyncCDPClient,
    *,
    site: str = DEFAULT_SITE,
    api_user: str = '',
    checkin_path: str = DEFAULT_CHECKIN_PATH,
    username: str = '',
    password: str = '',
    state_file: Path | None = None,
    force: bool = False,
    now: float | None = None,
    poll_interval: float = 0.5,
) -> dict[str, Any]:
    origin = validate_site_origin(site)
    today = _today_str(now)
    if state_file is not None and not force:
        existing = load_state(state_file)
        if existing and existing.get('date') == today and existing.get('status') in _SUCCESS_STATUSES:
            return existing

    try:
        targets = await cdp.list_targets()
    except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
        record = _make_record(
            date_str=today, status='unavailable',
            message='无法连接 Fedora 专用 Chrome（CDP 不可达）',
            mode='cdp', site=origin, now=now,
        )
        if state_file is not None:
            save_state(state_file, record)
        return record

    target = _resolve_anyrouter_target(targets, origin)
    created_fresh = False
    if not target and hasattr(cdp, 'create_target'):
        try:
            target = await cdp.create_target(f'{origin}/profile')
            created_fresh = True
        except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
            target = None

    if not target:
        record = _make_record(
            date_str=today, status='unavailable',
            message=f'Fedora Chrome 中未找到已打开的 {origin} 标签页',
            mode='cdp', site=origin, now=now,
        )
        if state_file is not None:
            save_state(state_file, record)
        return record

    if hasattr(cdp, 'navigate') and hasattr(cdp, 'click_point') and hasattr(cdp, 'clear_and_type'):
        record = await _run_cdp_ui_checkin(
            cdp, target,
            origin=origin, today=today,
            username=username, password=password,
            now=now, poll_interval=poll_interval,
            created_fresh=created_fresh,
        )
        if state_file is not None:
            save_state(state_file, record)
        return record

    try:
        raw = await cdp.evaluate_async(target, _build_browser_checkin_script(origin, api_user, checkin_path))
    except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
        record = _make_record(
            date_str=today, status='unavailable',
            message='执行 AnyRouter 页面签到脚本失败（浏览器通信中断）',
            mode='cdp', site=origin, now=now,
        )
        if state_file is not None:
            save_state(state_file, record)
        return record

    record = _interpret_browser_result(raw, today=today, mode='cdp', origin=origin, now=now)
    if state_file is not None:
        save_state(state_file, record)
    return record


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return int(s.getsockname()[1])


async def _bidi_call(
    ws: aiohttp.ClientWebSocketResponse,
    msg_id: int,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    await ws.send_json({'id': msg_id, 'method': method, 'params': params or {}})
    while True:
        remaining = max(0.2, deadline - time.monotonic()) if deadline is not None else 30.0
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError(f'BiDi timed out waiting for {method}')
        msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
        if msg.type == aiohttp.WSMsgType.TEXT:
            payload = json.loads(msg.data)
            if payload.get('id') == msg_id:
                return payload
        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
            break
    raise OSError(f'BiDi closed before response to {method}')


def _sanitized_browser_env() -> dict[str, str]:
    """清理传给无头浏览器的环境变量，防 BOTHEART_* 与模型密钥泄露。"""
    secret_suffixes = ('_API_KEY', '_KEY', '_SECRET', '_SECRET_KEY', '_TOKEN', '_PASSWORD', '_PWD', '_PASS', '_PASSPHRASE', '_COOKIE', '_CREDENTIAL')
    clean: dict[str, str] = {}
    for k, v in os.environ.items():
        up = k.upper()
        if up.startswith(('BOTHEART_', 'QDRANT__', 'OPENAI_', 'ANTHROPIC_', 'DEEPSEEK_', 'GITHUB_', 'GEMINI_', 'SILICONFLOW_', 'AWS_')):
            continue
        if any(up.endswith(s) for s in secret_suffixes):
            continue
        clean[k] = v
    return clean


async def _execute_firefox_bidi(profile_dir: Path, dashboard_url: str, expression: str,
                                *, firefox_bin: str = 'firefox', timeout: float = 35.0) -> Any:
    port = _pick_free_loopback_port()
    proc = subprocess.Popen(
        [firefox_bin, '--headless', '--profile', str(profile_dir), f'--remote-debugging-port={port}', 'about:blank'],
        env=_sanitized_browser_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=max(5.0, timeout)),
            trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            ws: aiohttp.ClientWebSocketResponse | None = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise OSError(f'Firefox exited prematurely (code {proc.returncode})')
                try:
                    ws = await session.ws_connect(
                        f'ws://127.0.0.1:{port}/session',
                        max_msg_size=4 * 1024 * 1024,
                    )
                    break
                except (aiohttp.ClientError, OSError) as exc:
                    last_err = exc
                    await asyncio.sleep(0.35)
            if ws is None:
                raise OSError(f'Firefox BiDi did not become ready: {last_err}')
            async with ws:
                await _bidi_call(ws, 1, 'session.new', {'capabilities': {}}, deadline=deadline)
                tree = await _bidi_call(ws, 2, 'browsingContext.getTree', {}, deadline=deadline)
                contexts = (tree.get('result') or {}).get('contexts') or []
                if not contexts:
                    raise RuntimeError('Firefox BiDi returned no browsing context')
                ctx = contexts[0]['context']
                await _bidi_call(ws, 3, 'browsingContext.navigate', {
                    'context': ctx,
                    'url': dashboard_url,
                    'wait': 'complete',
                }, deadline=deadline)
                ev = await _bidi_call(ws, 4, 'script.evaluate', {
                    'expression': expression,
                    'target': {'context': ctx},
                    'awaitPromise': True,
                    'resultOwnership': 'none',
                }, deadline=deadline)
                try:
                    await _bidi_call(ws, 5, 'session.end', {}, deadline=min(deadline, time.monotonic() + 2.0))
                except Exception:
                    pass
                result = ev.get('result') or {}
                remote = result.get('result') if isinstance(result, dict) else None
                return remote.get('value') if isinstance(remote, dict) else None
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, 5)
            except subprocess.TimeoutExpired:
                proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(proc.wait, 5)


async def run_firefox_checkin(
    profile_dir: Path,
    *,
    site: str = DEFAULT_SITE,
    api_user: str = '',
    checkin_path: str = DEFAULT_CHECKIN_PATH,
    state_file: Path | None = None,
    force: bool = False,
    now: float | None = None,
    bidi_executor=None,
) -> dict[str, Any]:
    """Run check-in using a persistent headless Firefox profile via WebDriver BiDi."""
    origin = validate_site_origin(site)
    today = _today_str(now)
    async with _async_state_lock(state_file):
        if state_file is not None and not force:
            existing = load_state(state_file)
            if existing and existing.get('date') == today and existing.get('status') in _SUCCESS_STATUSES:
                return existing

        if not profile_dir.is_dir():
            record = _make_record(
                date_str=today, status='unavailable',
                message=f'Fedora Firefox 档案目录不存在：{profile_dir.name}',
                mode='firefox', site=origin, now=now,
            )
            if state_file is not None:
                save_state(state_file, record)
            return record

        expression = _build_browser_checkin_script(origin, api_user, checkin_path)
        executor = bidi_executor or _execute_firefox_bidi
        try:
            raw = await executor(profile_dir, f'{origin}/dashboard', expression)
        except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
            record = _make_record(
                date_str=today, status='unavailable',
                message='Fedora 无头 Firefox 签到执行失败（可能档案正在占用或网络异常）',
                mode='firefox', site=origin, now=now,
            )
            if state_file is not None:
                save_state(state_file, record)
            return record

        record = _interpret_browser_result(raw, today=today, mode='firefox', origin=origin, now=now)
        if state_file is not None:
            save_state(state_file, record)
        return record


def _validate_checkin_path(checkin_path: str) -> str:
    clean = (checkin_path or "").strip()
    if not clean.startswith("/") or clean.startswith("//") or any(c in clean for c in ("\r", "\n", " ", "\\")):
        raise ValueError(f"非法的 AnyRouter 签到路径: {checkin_path!r}")
    return clean


def load_cookie_credential(path: Path) -> tuple[str, str]:
    """Read session cookie and New-Api-User ID from a private JSON credential file."""
    import stat as _stat

    if path.is_symlink():
        raise ValueError('Credential file must not be a symlink')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(str(path), flags)
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            raise ValueError('Credential file must be a regular file')
        if os.name != 'nt' and (st.st_mode & 0o077):
            raise PermissionError('Credential file permissions must be 0600 or stricter')
        if st.st_size > 64 * 1024:
            raise ValueError('Credential file too large')
        fh = os.fdopen(fd, 'r', encoding='utf-8')
        fd_owned = False
        with fh:
            data = json.load(fh)
    except BaseException:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise
    if not isinstance(data, dict):
        raise ValueError('Credential file must contain a JSON object')
    session_val = str(data.get('session') or '').strip()
    api_user = str(data.get('api_user') or '').strip()
    if not session_val or '\n' in session_val or '\r' in session_val or ';' in session_val:
        raise ValueError('Invalid AnyRouter session cookie')
    if not re.fullmatch(r'\d{1,12}', api_user):
        raise ValueError('Invalid AnyRouter api_user')
    return session_val, api_user


def _save_rotated_session(path: Path, new_session: str, api_user: str) -> None:
    import tempfile

    if not new_session or '\n' in new_session or '\r' in new_session or ';' in new_session:
        return
    if path.is_symlink():
        raise ValueError('Refusing to overwrite symlink credential file')
    payload = json.dumps({'session': new_session, 'api_user': api_user}, ensure_ascii=False).encode('utf-8')
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as fh:
            if hasattr(os, 'fchmod'):
                with contextlib.suppress(OSError):
                    os.fchmod(fh.fileno(), 0o600)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if hasattr(os, 'chmod'):
            with contextlib.suppress(OSError):
                os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


async def run_http_checkin(
    credential_file: Path,
    *,
    site: str = DEFAULT_SITE,
    checkin_path: str = DEFAULT_CHECKIN_PATH,
    state_file: Path | None = None,
    force: bool = False,
    now: float | None = None,
    session_factory=None,
) -> dict[str, Any]:
    origin = validate_site_origin(site)
    today = _today_str(now)
    async with _async_state_lock(state_file):
        if state_file is not None and not force:
            existing = load_state(state_file)
            if existing and existing.get('date') == today and existing.get('status') in _SUCCESS_STATUSES:
                return existing

        try:
            session_cookie, api_user = load_cookie_credential(credential_file)
        except (OSError, ValueError):
            record = _make_record(
                date_str=today, status='login_required',
                message='AnyRouter 凭证文件缺失或格式无效，请配置后重试',
                mode='http', site=origin, now=now,
            )
            if state_file is not None:
                save_state(state_file, record)
            return record

        headers = {
            'Cookie': f'session={session_cookie}',
            'New-Api-User': api_user,
            'Accept': 'application/json, text/plain, */*',
            'X-Requested-With': 'XMLHttpRequest',
            'Accept-Encoding': 'identity',
        }
        rotated_session = session_cookie

        def _capture_rotation(resp) -> None:
            nonlocal rotated_session
            if getattr(resp, 'status', 0) != 200:
                return
            morsel = resp.cookies.get('session')
            if morsel is None:
                return
            if str(morsel.get('max-age') or '').strip() == '0':
                return
            val = (morsel.value or '').strip()
            if not val or any(ch in val for ch in ('\r', '\n', ';')):
                return
            if val != rotated_session:
                rotated_session = val
                headers['Cookie'] = f'session={rotated_session}'

        async def _read_resp(resp) -> dict[str, Any]:
            buf = bytearray()
            if hasattr(resp.content, 'iter_chunked'):
                async for chunk in resp.content.iter_chunked(8192):
                    remain = (64 * 1024) - len(buf)
                    if remain <= 0:
                        break
                    buf.extend(chunk[:remain])
            else:
                buf.extend(await resp.content.read(64 * 1024))
            raw_bytes = bytes(buf)
            text = raw_bytes.decode('utf-8', errors='replace')
            parsed = None
            try:
                parsed = json.loads(text)
            except ValueError:
                pass
            if resp.status == 200 and isinstance(parsed, dict):
                _capture_rotation(resp)
            return {
                'status': resp.status,
                'contentType': resp.headers.get('Content-Type', ''),
                'json': parsed if isinstance(parsed, dict) else None,
                'body': '' if isinstance(parsed, dict) else text[:500],
            }

        client_cm = (
            session_factory() if session_factory is not None
            else aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15),
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        )
        try:
            async with client_cm as client:
                async with client.get(f'{origin}/api/user/self', headers=headers, allow_redirects=False) as resp:
                    self_resp = await _read_resp(resp)
                if self_resp['status'] != 200 or not self_resp['json'] or self_resp['json'].get('success') is not True:
                    status, msg = _evaluate_http_exchange(self_resp, step='self')
                    record = _make_record(date_str=today, status=status, message=msg, mode='http', site=origin, now=now)
                else:
                    user_data = self_resp['json'].get('data') or {}
                    safe_checkin_path = _validate_checkin_path(checkin_path)
                    async with client.post(
                        f'{origin}{safe_checkin_path}',
                        headers={**headers, 'Content-Type': 'application/json'},
                        data=b'{}',
                        allow_redirects=False,
                    ) as resp:
                        sign_resp = await _read_resp(resp)
                    if sign_resp['status'] == 404 and safe_checkin_path != '/api/user/sign_in':
                        async with client.post(
                            f'{origin}/api/user/sign_in',
                            headers={**headers, 'Content-Type': 'application/json'},
                            data=b'{}',
                            allow_redirects=False,
                        ) as resp:
                            sign_resp = await _read_resp(resp)
                    if sign_resp['status'] == 200 and sign_resp['json'] and sign_resp['json'].get('success') is True:
                        try:
                            async with client.get(f'{origin}/api/user/self', headers=headers, allow_redirects=False) as resp:
                                after_resp = await _read_resp(resp)
                            if after_resp['status'] == 200 and after_resp['json'] and after_resp['json'].get('success') is True:
                                user_data = after_resp['json'].get('data') or user_data
                        except (aiohttp.ClientError, OSError, TimeoutError):
                            # 签到已成功时，后续余额刷新失败绝不覆盖签到成功结果
                            pass
                    status, msg = _evaluate_http_exchange(sign_resp, step='sign_in', user_data=user_data)
                    record = _make_record(
                        date_str=today, status=status, message=msg,
                        quota_text=_format_quota(user_data), mode='http', site=origin, now=now,
                    )
        except (aiohttp.ClientError, OSError, TimeoutError):
            record = _make_record(
                date_str=today, status='unavailable',
                message='连接 AnyRouter 网络失败，稍后重试',
                mode='http', site=origin, now=now,
            )

        if rotated_session != session_cookie and record['status'] in _SUCCESS_STATUSES:
            try:
                _save_rotated_session(credential_file, rotated_session, api_user)
            except OSError:
                pass
        if state_file is not None:
            save_state(state_file, record)
        return record


async def run_configured(*, force: bool = False, environ: dict[str, str] | None = None) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    mode = (env.get('BOTHEART_ANYROUTER_MODE') or 'cdp').strip().lower()
    site = (env.get('BOTHEART_ANYROUTER_SITE') or DEFAULT_SITE).strip()
    checkin_path = (env.get('BOTHEART_ANYROUTER_CHECKIN_PATH') or DEFAULT_CHECKIN_PATH).strip()
    api_user = (env.get('BOTHEART_ANYROUTER_API_USER') or '').strip()
    state_raw = (env.get('BOTHEART_ANYROUTER_STATE_FILE') or '').strip()
    state_file = Path(state_raw) if state_raw else (Path.home() / '.local' / 'state' / 'botheart-anyrouter' / 'last_checkin.json')

    if mode == 'firefox':
        prof_raw = (env.get('BOTHEART_ANYROUTER_FIREFOX_PROFILE') or '').strip()
        if not prof_raw:
            raise ValueError('Configure BOTHEART_ANYROUTER_FIREFOX_PROFILE for firefox mode')
        return await run_firefox_checkin(
            Path(prof_raw),
            site=site,
            api_user=api_user,
            checkin_path=checkin_path,
            state_file=state_file,
            force=force,
        )
    if mode == 'cdp':
        cdp_url = (env.get('BOTHEART_ANYROUTER_CHROME_CDP') or 'http://127.0.0.1:9225').strip()
        username = (env.get('BOTHEART_ANYROUTER_USERNAME') or '').strip()
        password = env.get('BOTHEART_ANYROUTER_PASSWORD') or ''
        return await run_cdp_checkin(
            LoopbackAnyRouterCDP(cdp_url),
            site=site,
            api_user=api_user,
            checkin_path=checkin_path,
            username=username,
            password=password,
            state_file=state_file,
            force=force,
        )
    if mode == 'http':
        cred_raw = (env.get('BOTHEART_ANYROUTER_CREDENTIAL_FILE') or '').strip()
        cred_file = Path(cred_raw) if cred_raw else (Path.home() / '.config' / 'botheart-anyrouter' / 'session.json')
        return await run_http_checkin(
            cred_file,
            site=site,
            checkin_path=checkin_path,
            state_file=state_file,
            force=force,
        )
    raise ValueError(f'Unsupported BOTHEART_ANYROUTER_MODE: {mode}')


def main() -> None:
    import sys

    force = '--force' in sys.argv[1:]
    result = asyncio.run(run_configured(force=force))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
