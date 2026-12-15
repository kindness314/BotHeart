"""Private transport for the Fedora Douyin recovery service."""
import base64
import binascii
import json
import re
import time
from io import BytesIO
from pathlib import Path

import aiohttp
from PIL import Image

_MAX_REPLY = 128 * 1024
_STATES = frozenset({'unavailable', 'login_required', 'checking', 'ready', 'expired', 'account_mismatch'})


def recovery_view(data, op, *, now):
    """Allow only fixed states or a fresh bounded PNG challenge."""
    if not isinstance(data, dict):
        return {'state': 'unavailable'}
    state = data.get('state')
    if isinstance(state, str) and state in _STATES:
        return {'state': state}
    if state == 'qr' and op in ('start', 'poll'):
        image, expires = data.get('image'), data.get('expires_at')
        if (isinstance(image, str) and len(image) <= 96 * 1024
                and re.fullmatch(r'iVBORw0KGgo[A-Za-z0-9+/]*={0,2}', image)
                and type(expires) is int and now < expires <= now + 120
                and _valid_png(image)):
            return {'state': 'qr', 'image': image, 'expires_at': expires}
    return {'state': 'unavailable'}


def _valid_png(encoded: str) -> bool:
    try:
        with Image.open(BytesIO(base64.b64decode(encoded, validate=True)), formats=['PNG']) as image:
            if not (1 <= image.width <= 1024 and 1 <= image.height <= 1024) or image.n_frames != 1:
                return False
            image.verify()
        return True
    except (binascii.Error, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return False


async def request_recovery(socket_path: str, token: str, op: str, device_scope: str) -> dict:
    if (not Path(socket_path).is_absolute() or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token)):
        return {'state': 'unconfigured'}
    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=socket_path), timeout=aiohttp.ClientTimeout(total=10),
            trust_env=False, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            async with session.post('http://localhost/douyin/recovery', json={'op': op, 'device': device_scope},
                                    allow_redirects=False, headers={'Authorization': f'Bearer {token}',
                                                                   'Accept-Encoding': 'identity'}) as response:
                if (response.status == 200 and response.content_type == 'application/json'
                        and response.headers.get('Content-Encoding', 'identity') == 'identity'):
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(8192):
                        if len(body) + len(chunk) > _MAX_REPLY:
                            return {'state': 'unavailable'}
                        body.extend(chunk)
                    return recovery_view(json.loads(body), op, now=time.time())
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
        pass
    return {'state': 'unavailable'}


_STREAK_STATES = frozenset({
    'already_renewed', 'due', 'broken_to_recover', 'renewed_confirmed',
    'sent_confirmed', 'uncertain', 'draft_not_empty', 'editor_obscured',
    'scheduled_future', 'login_required', 'account_mismatch', 'target_mismatch',
    'disabled', 'unavailable', 'unknown', 'unconfigured',
})


def _clean_short_list(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw[:12]:
        if isinstance(item, str):
            s = item.strip()[:40]
            if s:
                out.append(s)
    return out


def streak_view(data) -> dict:
    """Allow only bounded non-sensitive streak status fields."""
    if not isinstance(data, dict):
        return {'status': 'unavailable', 'message': '抖音火花服务响应无效'}
    status = data.get('status')
    if not isinstance(status, str) or status not in _STREAK_STATES:
        return {'status': 'unavailable', 'message': '抖音火花状态未知'}
    days = data.get('days')
    state_code = data.get('state_code')
    checked_at = data.get('checked_at')
    chat_tabs = data.get('chat_tabs')
    view = {
        'date': str(data.get('date') or '')[:16],
        'target': str(data.get('target') or '')[:64],
        'status': status,
        'days': days if type(days) is int and 0 <= days <= 100000 else 0,
        'state_code': state_code if type(state_code) is int and 0 <= state_code <= 10 else 0,
        'level': str(data.get('level') or '')[:40],
        'message_confirmed': bool(data.get('message_confirmed')),
        'streak_confirmed': bool(data.get('streak_confirmed')),
        'auto_send_enabled': bool(data.get('auto_send_enabled')),
        'checked_at': checked_at if type(checked_at) is int and checked_at >= 0 else 0,
        'message': str(data.get('message') or '')[:360],
    }
    if type(chat_tabs) is int and 0 <= chat_tabs <= 20:
        view['chat_tabs'] = chat_tabs
    if 'healed' in data:
        view['healed'] = bool(data.get('healed'))
    if 'due_targets' in data:
        view['due_targets'] = _clean_short_list(data.get('due_targets'))
    if 'unreplied_targets' in data:
        view['unreplied_targets'] = _clean_short_list(data.get('unreplied_targets'))
    if 'broken_targets' in data:
        view['broken_targets'] = _clean_short_list(data.get('broken_targets'))
    if 'confirmed_recover_targets' in data:
        view['confirmed_recover_targets'] = _clean_short_list(data.get('confirmed_recover_targets'))
    return view


async def request_streak(socket_path: str, token: str, op: str = 'status', *, target: str = '') -> dict:
    if op not in ('status', 'renew', 'manual_renew', 'health', 'heal', 'heal_reload', 'confirm_recover'):
        raise ValueError(f'Unsupported streak op: {op}')
    if not socket_path or not Path(socket_path).is_absolute() or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token):
        return {'status': 'unconfigured', 'message': '抖音火花服务未配置'}
    try:
        req_timeout = 180 if op in ('renew', 'manual_renew', 'confirm_recover') else 30
        req_payload: dict[str, str] = {'op': op}
        cleaned_target = (target or '').strip()[:64]
        if op == 'confirm_recover' and cleaned_target:
            req_payload['target'] = cleaned_target
        async with aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=socket_path), timeout=aiohttp.ClientTimeout(total=req_timeout),
            trust_env=False, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            async with session.post(
                'http://localhost/douyin/streak',
                json=req_payload,
                allow_redirects=False,
                headers={'Authorization': f'Bearer {token}', 'Accept-Encoding': 'identity'},
            ) as response:
                if (response.status == 200 and response.content_type == 'application/json'
                        and response.headers.get('Content-Encoding', 'identity') == 'identity'):
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(4096):
                        if len(body) + len(chunk) > 16 * 1024:
                            return {'status': 'unavailable', 'message': '抖音火花服务响应过大'}
                        body.extend(chunk)
                    return streak_view(json.loads(body))
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
        pass
    return {'status': 'unavailable', 'message': '无法连接 Fedora 抖音火花服务'}
