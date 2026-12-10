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
    if parsed.scheme != 'https' or not parsed.hostname or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        raise ValueError('AnyRouter site must be a clean https://host origin')
    port = f':{parsed.port}' if parsed.port else ''
    return f'https://{parsed.hostname}{port}'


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
        raw = path.read_text(encoding='utf-8')
        data = json.loads(raw)
        if isinstance(data, dict) and data.get('status') in VALID_STATUSES:
            return data
    except (OSError, ValueError):
        pass
    return None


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
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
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
    origin_json = json.dumps(expected_origin)
    api_user_json = json.dumps(configured_api_user.strip())
    checkin_json = json.dumps(checkin_path.strip() or DEFAULT_CHECKIN_PATH)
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

    def __init__(self, cdp_url: str, *, timeout: float = 20.0) -> None:
        self._client = AiohttpCDPClient(cdp_url, timeout=timeout)

    async def list_targets(self) -> list[dict[str, Any]]:
        return await self._client.list_targets()

    async def evaluate_async(self, target: str | CDPTargetRef, expression: str) -> Any:
        return await self._client.evaluate(target, expression, await_promise=True)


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
        if not target:
            return {'state': 'unavailable', 'message': f'Fedora Chrome 中未找到 {origin} 标签页'}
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
    state_file: Path | None = None,
    force: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    with _state_lock(state_file):
        return await _run_cdp_checkin_locked(
            cdp, site=site, api_user=api_user, checkin_path=checkin_path,
            state_file=state_file, force=force, now=now,
        )


async def _run_cdp_checkin_locked(
    cdp: AsyncCDPClient,
    *,
    site: str = DEFAULT_SITE,
    api_user: str = '',
    checkin_path: str = DEFAULT_CHECKIN_PATH,
    state_file: Path | None = None,
    force: bool = False,
    now: float | None = None,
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
    if not target:
        record = _make_record(
            date_str=today, status='unavailable',
            message=f'Fedora Chrome 中未找到已打开的 {origin} 标签页',
            mode='cdp', site=origin, now=now,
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


async def _bidi_call(ws: aiohttp.ClientWebSocketResponse, msg_id: int, method: str,
                     params: dict[str, Any] | None = None) -> dict[str, Any]:
    await ws.send_json({'id': msg_id, 'method': method, 'params': params or {}})
    async for msg in ws:
        if msg.type == aiohttp.WSMsgType.TEXT:
            payload = json.loads(msg.data)
            if payload.get('id') == msg_id:
                return payload
        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
            break
    raise OSError(f'BiDi closed before response to {method}')


async def _execute_firefox_bidi(profile_dir: Path, dashboard_url: str, expression: str,
                                *, firefox_bin: str = 'firefox', timeout: float = 35.0) -> Any:
    port = _pick_free_loopback_port()
    proc = subprocess.Popen(
        [firefox_bin, '--headless', '--profile', str(profile_dir), f'--remote-debugging-port={port}', 'about:blank'],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise OSError(f'Firefox exited prematurely (code {proc.returncode})')
            try:
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=max(5.0, deadline - time.monotonic())),
                    trust_env=False,
                    cookie_jar=aiohttp.DummyCookieJar(),
                ) as session:
                    async with session.ws_connect(f'ws://127.0.0.1:{port}/session') as ws:
                        await _bidi_call(ws, 1, 'session.new', {'capabilities': {}})
                        tree = await _bidi_call(ws, 2, 'browsingContext.getTree', {})
                        contexts = (tree.get('result') or {}).get('contexts') or []
                        if not contexts:
                            raise RuntimeError('Firefox BiDi returned no browsing context')
                        ctx = contexts[0]['context']
                        await _bidi_call(ws, 3, 'browsingContext.navigate', {
                            'context': ctx,
                            'url': dashboard_url,
                            'wait': 'complete',
                        })
                        ev = await _bidi_call(ws, 4, 'script.evaluate', {
                            'expression': expression,
                            'target': {'context': ctx},
                            'awaitPromise': True,
                            'resultOwnership': 'none',
                        })
                        try:
                            await _bidi_call(ws, 5, 'session.end', {})
                        except Exception:
                            pass
                        result = ev.get('result') or {}
                        remote = result.get('result') if isinstance(result, dict) else None
                        return remote.get('value') if isinstance(remote, dict) else None
            except (aiohttp.ClientError, OSError) as exc:
                last_err = exc
                await asyncio.sleep(0.35)
        raise OSError(f'Firefox BiDi did not become ready: {last_err}')
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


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


def load_cookie_credential(path: Path) -> tuple[str, str]:
    """Read session cookie and New-Api-User ID from a private JSON credential file."""
    data = json.loads(path.read_text(encoding='utf-8'))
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
    if not new_session or '\n' in new_session or '\r' in new_session or ';' in new_session:
        return
    tmp = path.with_name(f'.{path.name}.tmp.{os.getpid()}')
    tmp.write_text(json.dumps({'session': new_session, 'api_user': api_user}, ensure_ascii=False), encoding='utf-8')
    if hasattr(os, 'chmod'):
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    tmp.replace(path)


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
        morsel = resp.cookies.get('session')
        if morsel is not None and morsel.value and morsel.value != rotated_session:
            rotated_session = morsel.value
            headers['Cookie'] = f'session={rotated_session}'

    async def _read_resp(resp) -> dict[str, Any]:
        _capture_rotation(resp)
        raw_bytes = await resp.content.read(64 * 1024)
        text = raw_bytes.decode('utf-8', errors='replace')
        parsed = None
        try:
            parsed = json.loads(text)
        except ValueError:
            pass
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
                async with client.post(
                    f'{origin}{checkin_path}',
                    headers={**headers, 'Content-Type': 'application/json'},
                    data=b'{}',
                    allow_redirects=False,
                ) as resp:
                    sign_resp = await _read_resp(resp)
                if sign_resp['status'] == 404 and checkin_path != '/api/user/sign_in':
                    async with client.post(
                        f'{origin}/api/user/sign_in',
                        headers={**headers, 'Content-Type': 'application/json'},
                        data=b'{}',
                        allow_redirects=False,
                    ) as resp:
                        sign_resp = await _read_resp(resp)
                if sign_resp['status'] == 200 and sign_resp['json'] and sign_resp['json'].get('success') is True:
                    async with client.get(f'{origin}/api/user/self', headers=headers, allow_redirects=False) as resp:
                        after_resp = await _read_resp(resp)
                    if after_resp['status'] == 200 and after_resp['json'] and after_resp['json'].get('success') is True:
                        user_data = after_resp['json'].get('data') or user_data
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

    if rotated_session != session_cookie:
        try:
            _save_rotated_session(credential_file, rotated_session, api_user)
        except OSError:
            pass
    if state_file is not None:
        save_state(state_file, record)
    return record


async def run_configured(*, force: bool = False, environ: dict[str, str] | None = None) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    mode = (env.get('BOTHEART_ANYROUTER_MODE') or 'firefox').strip().lower()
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
        cdp_url = (env.get('BOTHEART_ANYROUTER_CHROME_CDP') or 'http://127.0.0.1:9223').strip()
        return await run_cdp_checkin(
            LoopbackAnyRouterCDP(cdp_url),
            site=site,
            api_user=api_user,
            checkin_path=checkin_path,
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
