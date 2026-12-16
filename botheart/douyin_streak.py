"""Controlled Douyin streak renewal (single or multi-conversation allowlist) with strict send gates.

Safety invariants (per plan.md):
- Every target conversation is bound by unforgeable IDs (`conv_id`, `owner_uid`,
  `peer_sec_uid`) plus display title sanity check.
- Today's streak state is read from Douyin's server-authoritative
  `a:consecutive_chat_data` interval schedule (`state=1` already renewed,
  `state=2` due today, `state=3` broken/to-recover -> never cross-day send).
- Optional `not_before_date` (YYYY-MM-DD in Asia/Shanghai) hard-blocks any send
  before that calendar date so multi-target rollout can be staged safely.
- At most ONE send attempt per target per Shanghai calendar day; persisted
  atomically BEFORE typing/sending so process restarts and concurrent triggers
  produce zero duplicate sends.
- Only sends fixed text `"1"` when target identity matches, state is `due`,
  and the message input box has no unsent draft.
- Never reads or logs private message bodies, cookies, or verification codes.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows local tests
    fcntl = None

import aiohttp

from botheart.douyin_recovery_chrome import (
    CDPTargetRef,
    heal_douyin_chat_targets,
    list_douyin_chat_targets,
    resolve_douyin_chat_target,
)

SHANGHAI_TZ = timezone(timedelta(hours=8))
FIXED_RENEW_TEXT = '1'
TERMINAL_ATTEMPT_STATUSES = frozenset({
    'attempting',
    'renewed_confirmed',
    'sent_confirmed',
    'uncertain',
})
VALID_STREAK_STATUSES = frozenset({
    'already_renewed',
    'due',
    'broken_to_recover',
    'renewed_confirmed',
    'sent_confirmed',
    'uncertain',
    'draft_not_empty',
    'editor_obscured',
    'scheduled_future',
    'login_required',
    'account_mismatch',
    'target_mismatch',
    'disabled',
    'unavailable',
    'unknown',
    'unconfigured',
})

_STREAK_PROBE_SCRIPT = r"""
(() => {
  const visible = el => {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && getComputedStyle(el).visibility === 'visible';
  };
  const show = sel => Array.from(document.querySelectorAll(sel)).filter(visible);
  if (location.origin !== 'https://www.douyin.com' || location.pathname !== '/chat') {
    return { pageState: 'unavailable' };
  }
  const loginFields = show('input').map(el => String(el.placeholder || ''));
  const hasLoginForm = loginFields.some(l => /手机号|phone number/i.test(l))
    && loginFields.some(l => /验证码|verification code/i.test(l));
  const labels = new Set(
    show('h1,h2,h3,[role="heading"],div,span,p')
      .filter(el => el.childElementCount === 0
        && !el.closest('[data-e2e="msg-item-content"], [data-e2e="conversation-item"]'))
      .map(el => String(el.textContent || '').trim().toLowerCase())
  );
  const hasQrLogin = (labels.has('log in to douyin') && labels.has('scan to log in'))
    || (labels.has('登录抖音') && labels.has('扫码登录'));
  const headers = show('.RightPanelHeadertitle');
  const convItems = show('[data-e2e="conversation-item"]');
  const hasChatShell = headers.length > 0 || convItems.length > 0;
  if ((hasLoginForm || hasQrLogin) && hasChatShell) return { pageState: 'unavailable' };
  if (hasLoginForm || hasQrLogin) return { pageState: 'login_required' };
  if (!hasChatShell) return { pageState: 'unavailable' };

  let convId = '';
  let ownerUid = '';
  let ownerSecUid = '';
  let peerSecUid = '';
  let sortOrder = '';
  let consecutiveChat = '';
  let consecutiveChatData = '';
  let consecutiveUpdateMs = -1;
  let lastMsgId = '';
  let lastMsgTime = 0;

  const parseUpdateMs = raw => {
    try {
      const obj = JSON.parse(String(raw || ''));
      const t = Number(obj && obj.update_time_ms);
      return Number.isFinite(t) ? t : 0;
    } catch (_) {
      return 0;
    }
  };

  const inspectNode = node => {
    if (!node) return;
    const fk = Object.keys(node).find(k => k.startsWith('__reactFiber$'));
    let cur = fk ? node[fk] : null;
    for (let d = 0; d < 14 && cur; d++) {
      const p = cur.memoizedProps;
      if (p && typeof p === 'object') {
        const conv = p.conversation || p.curConversation;
        if (conv && typeof conv === 'object') {
          if (!convId && conv.id) convId = String(conv.id);
          if (!peerSecUid && (conv.toParticipantSecUserId || conv._toParticipantSecUserId)) {
            peerSecUid = String(conv.toParticipantSecUserId || conv._toParticipantSecUserId);
          }
          if (!ownerUid && conv.coreInfo && conv.coreInfo.owner) {
            ownerUid = String(conv.coreInfo.owner);
          }
          if (!sortOrder && conv.sortOrder != null) sortOrder = String(conv.sortOrder);
          const lm = conv.lastMessage || conv.lastMsg || conv._lastMessage;
          if (lm && typeof lm === 'object') {
            const mid = lm.serverId || lm.id || lm.clientId || lm.msgId || '';
            if (!lastMsgId && mid) lastMsgId = String(mid);
            const mt = Number(lm.createdAt || lm.createTime || lm.serverCreateTime || 0);
            if (Number.isFinite(mt) && mt > lastMsgTime) lastMsgTime = mt;
          }
          const extCandidates = [conv.ext, conv.coreInfo && conv.coreInfo.innerExt];
          for (const ext of extCandidates) {
            if (!ext || typeof ext !== 'object') continue;
            if (!consecutiveChat && ext['a:consecutive_chat']) consecutiveChat = String(ext['a:consecutive_chat']);
            if (ext['a:consecutive_chat_data']) {
              const cand = String(ext['a:consecutive_chat_data']);
              const candMs = parseUpdateMs(cand);
              if (!consecutiveChatData || candMs >= consecutiveUpdateMs) {
                consecutiveChatData = cand;
                consecutiveUpdateMs = candMs;
              }
            }
          }
        }
        if (!ownerSecUid && p.opponentUserProfile && p.opponentUserProfile.owner_sec_uid) {
          ownerSecUid = String(p.opponentUserProfile.owner_sec_uid);
        }
      }
      cur = cur.return;
    }
  };

  inspectNode(document.querySelector('.RightPanelHeadertitleContainer .commonStreakstreakContainer'));
  inspectNode(document.querySelector('.RightPanelHeadertitle'));
  const msgDomCount = document.querySelectorAll('[data-e2e="msg-item-content"]').length;

  const editor = document.querySelector('.messageEditorinputArea');
  let editorInfo = null;
  if (editor && visible(editor)) {
    const raw = String(editor.textContent || '');
    const stripped = raw.replace(/[\u200B-\u200D\uFEFF\s]/g, '');
    const hasMedia = Boolean(editor.querySelector && editor.querySelector('img,video,canvas,[data-e2e*="image"],[data-e2e*="file"]'));
    const r = editor.getBoundingClientRect();
    const cx = Math.round(r.x + Math.min(40, r.width / 2));
    const cy = Math.round(r.y + r.height / 2);
    const hit = typeof document.elementFromPoint === 'function' ? document.elementFromPoint(cx, cy) : editor;
    const obscured = Boolean(hit && hit !== editor && !editor.contains(hit));
    editorInfo = {
      isEmpty: stripped.length === 0 && !hasMedia,
      isSingleOne: stripped === '1' && !hasMedia,
      obscured,
      x: cx,
      y: cy,
    };
  }

  return {
    pageState: 'authenticated',
    headerCount: headers.length,
    headerTitle: headers.length === 1 ? String(headers[0].textContent || '').trim() : '',
    convId,
    ownerUid,
    ownerSecUid,
    peerSecUid,
    sortOrder,
    lastMsgId,
    lastMsgTime,
    msgDomCount,
    consecutiveChat,
    consecutiveChatData,
    editor: editorInfo,
  };
})()
"""

_LIST_STREAKS_SCRIPT = r"""
(async () => {
  // Read-only scan of left conversation list streak metadata ONLY (never message text).
  const wait = ms => new Promise(r => setTimeout(r, ms));
  const visible = el => {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && getComputedStyle(el).visibility === 'visible';
  };
  const show = sel => Array.from(document.querySelectorAll(sel)).filter(visible);
  if (location.origin !== 'https://www.douyin.com' || location.pathname !== '/chat') {
    return { pageState: 'unavailable', items: {} };
  }
  const loginFields = show('input').map(el => String(el.placeholder || ''));
  const hasLoginForm = loginFields.some(l => /手机号|phone number/i.test(l))
    && loginFields.some(l => /验证码|verification code/i.test(l));
  const labels = new Set(
    show('h1,h2,h3,[role="heading"],div,span,p')
      .filter(el => el.childElementCount === 0
        && !el.closest('[data-e2e="msg-item-content"], [data-e2e="conversation-item"]'))
      .map(el => String(el.textContent || '').trim().toLowerCase())
  );
  const hasQrLogin = (labels.has('log in to douyin') && labels.has('scan to log in'))
    || (labels.has('登录抖音') && labels.has('扫码登录'));
  const headers = show('.RightPanelHeadertitle');
  const convItems = show('[data-e2e="conversation-item"]');
  const hasChatShell = headers.length > 0 || convItems.length > 0;
  if ((hasLoginForm || hasQrLogin) && hasChatShell) return { pageState: 'unavailable', items: {} };
  if (hasLoginForm || hasQrLogin) return { pageState: 'login_required', items: {} };
  if (!hasChatShell) return { pageState: 'unavailable', items: {} };

  const items = {};
  const parseUpdateMs = raw => {
    try {
      const obj = JSON.parse(String(raw || ''));
      const t = Number(obj && obj.update_time_ms);
      return Number.isFinite(t) ? t : 0;
    } catch (_) {
      return 0;
    }
  };
  const addConv = conv => {
    if (!conv || typeof conv !== 'object') return;
    const id = String(conv.id || '');
    if (!id.startsWith('0:1:')) return;
    const ext1 = conv.ext && typeof conv.ext === 'object' ? conv.ext : null;
    const ext2 = conv.coreInfo && conv.coreInfo.innerExt && typeof conv.coreInfo.innerExt === 'object' ? conv.coreInfo.innerExt : null;
    const raw = (ext1 && ext1['a:consecutive_chat_data']) || (ext2 && ext2['a:consecutive_chat_data']) || '';
    if (!raw) return;
    const rawStr = String(raw);
    const newMs = parseUpdateMs(rawStr);
    const prev = items[id];
    if (prev && prev._updateMs > newMs) return;
    items[id] = {
      convId: id,
      peerSecUid: String(conv.toParticipantSecUserId || conv._toParticipantSecUserId || (prev && prev.peerSecUid) || ''),
      consecutiveChatData: rawStr,
      _updateMs: newMs,
    };
  };

  let ownerSecUid = '';
  const grabVisible = () => {
    const nodes = Array.from(document.querySelectorAll('[data-e2e="conversation-item"], [class*="conversationItem"], [class*="ConversationItem"], .commonStreakstreakContainer, .RightPanelHeadertitle'));
    for (const el of nodes) {
      const fk = Object.keys(el).find(k => k.startsWith('__reactFiber$'));
      let cur = fk ? el[fk] : null;
      for (let d = 0; d < 16 && cur; d++) {
        const p = cur.memoizedProps;
        if (p && typeof p === 'object') {
          if (p.conversation) addConv(p.conversation);
          if (p.curConversation) addConv(p.curConversation);
          if (!ownerSecUid && p.opponentUserProfile && p.opponentUserProfile.owner_sec_uid) {
            ownerSecUid = String(p.opponentUserProfile.owner_sec_uid);
          }
          for (const listKey of ['conversationList', 'conversations', 'list', 'dataSource', 'items']) {
            const arr = p[listKey];
            if (Array.isArray(arr) && arr.length > 0 && arr.length < 500) {
              for (const entry of arr) addConv(entry && (entry.conversation || entry));
            }
          }
        }
        cur = cur.return;
      }
    }
  };

  grabVisible();
  const scroller = document.querySelector('.conversationConversationListwrapper');
  if (scroller && scroller.scrollHeight > scroller.clientHeight + 20) {
    const origTop = scroller.scrollTop;
    const step = Math.max(200, Math.floor(scroller.clientHeight * 0.65));
    let y = 0;
    let lazyLoads = 0;
    for (let guard = 0; guard < 48; guard++) {
      scroller.scrollTop = y;
      await wait(80);
      grabVisible();
      const atBottom = scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 2;
      if (atBottom) {
        if (lazyLoads < 6) {
          const prevH = scroller.scrollHeight;
          await wait(240);
          grabVisible();
          if (scroller.scrollHeight > prevH + 10) {
            lazyLoads += 1;
            y += step;
            continue;
          }
        }
        break;
      }
      y += step;
    }
    scroller.scrollTop = origTop;
  }
  return { pageState: 'authenticated', items, ownerSecUid };
})()
"""


def _build_find_conv_item_script(expected_conv_id: str) -> str:
    target_json = json.dumps(expected_conv_id)
    return f"""
(async () => {{
  const expectedId = {target_json};
  const wait = ms => new Promise(r => setTimeout(r, ms));
  const visible = el => {{
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility === 'visible';
  }};
  const findRendered = () => {{
    const items = Array.from(document.querySelectorAll('.conversationConversationItemwrapper, [data-e2e="conversation-item"], [class*="conversationItem"], [class*="ConversationItem"]')).filter(visible);
    for (const item of items) {{
      const fk = Object.keys(item).find(k => k.startsWith('__reactFiber$'));
      let cur = fk ? item[fk] : null;
      for (let d = 0; d < 12 && cur; d++) {{
        const p = cur.memoizedProps;
        const conv = p && (p.conversation || p.item || p.data);
        if (conv && String(conv.id || '') === expectedId) {{
          return item.closest('.conversationConversationItemwrapper') || item;
        }}
        cur = cur.return;
      }}
    }}
    return null;
  }};

  let matched = findRendered();
  if (!matched) {{
    const scroller = document.querySelector('.conversationConversationListwrapper');
    if (scroller && scroller.scrollHeight > scroller.clientHeight + 20) {{
      const step = Math.max(200, Math.floor(scroller.clientHeight * 0.65));
      let y = 0;
      let lazyLoads = 0;
      for (let guard = 0; guard < 48; guard++) {{
        scroller.scrollTop = y;
        await wait(80);
        matched = findRendered();
        if (matched) break;
        const atBottom = scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 2;
        if (atBottom) {{
          if (lazyLoads < 6) {{
            const prevH = scroller.scrollHeight;
            await wait(260);
            matched = findRendered();
            if (matched) break;
            if (scroller.scrollHeight > prevH + 10) {{
              lazyLoads += 1;
              y += step;
              continue;
            }}
          }}
          break;
        }}
        y += step;
      }}
    }}
  }}
  if (!matched) return {{ found: false }};
  matched.scrollIntoView({{ behavior: 'instant', block: 'center', inline: 'nearest' }});
  await wait(80);
  let r = matched.getBoundingClientRect();
  if (r.height > 0 && (r.y < 0 || r.bottom > window.innerHeight)) {{
    const scroller = document.querySelector('.conversationConversationListwrapper');
    if (scroller) {{
      scroller.scrollTop = Math.max(0, scroller.scrollTop + r.y - 80);
      await wait(80);
      r = matched.getBoundingClientRect();
    }}
  }}
  if (r.height <= 0 || r.y < 0 || r.bottom > window.innerHeight) return {{ found: false }};
  // Dispatch full mousedown+mouseup+click sequence so Douyin React handlers trigger reliably even in hidden Xvfb windows.
  const evOpts = {{ bubbles: true, cancelable: true, button: 0, buttons: 1, view: window }};
  matched.dispatchEvent(new MouseEvent('mousedown', evOpts));
  matched.dispatchEvent(new MouseEvent('mouseup', {{ bubbles: true, cancelable: true, button: 0, buttons: 0, view: window }}));
  matched.dispatchEvent(new MouseEvent('click', {{ bubbles: true, cancelable: true, button: 0, buttons: 0, view: window }}));
  return {{ found: true, selectedByDom: true, x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) }};
}})()
"""


def _conv_contains_uid(conv_id: str, owner_uid: str) -> bool:
    parts = (conv_id or '').split(':')
    return len(parts) >= 4 and parts[0] == '0' and parts[1] == '1' and owner_uid in parts[2:4]


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool) or value is None or value == '':
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _strip_days_suffix(query: str) -> str:
    """去除展示文案中附带的 (144天) / （144天） 后缀，确保按提醒文案复制昵称时准确匹配。"""
    return re.sub(r'\s*[（(]\s*\d+\s*天\s*[）)]\s*$', '', (query or '').strip()).strip()


def evaluate_streak_data(raw_json: str, *, now: float | None = None) -> dict[str, Any]:
    """Classify today's authoritative streak status from Douyin's a:consecutive_chat_data."""
    ts = time.time() if now is None else now
    if not raw_json or not isinstance(raw_json, str):
        return {'status': 'unknown', 'days': 0, 'state_code': 0, 'level': '', 'update_time_ms': 0}
    try:
        data = json.loads(raw_json)
    except ValueError:
        return {'status': 'unknown', 'days': 0, 'state_code': 0, 'level': '', 'update_time_ms': 0}
    if not isinstance(data, dict):
        return {'status': 'unknown', 'days': 0, 'state_code': 0, 'level': '', 'update_time_ms': 0}
    infos = data.get('flame_infos')
    update_time_ms = _safe_int(data.get('update_time_ms'), 0)
    if not isinstance(infos, list) or not infos:
        return {'status': 'unknown', 'days': 0, 'state_code': 0, 'level': '', 'update_time_ms': update_time_ms}

    matched = None
    max_end = 0.0
    last_days = 0
    for item in infos:
        if not isinstance(item, dict):
            continue
        start = item.get('start')
        end = item.get('end')
        if isinstance(end, (int, float)) and end > max_end:
            max_end = float(end)
            last_days = _safe_int(item.get('days') or item.get('real_days'), last_days)
        if isinstance(start, (int, float)) and isinstance(end, (int, float)) and start <= ts < end:
            matched = item
            break
    if matched is None:
        expire_time = data.get('expire_time')
        expired_by_schedule = (max_end > 0 and ts >= max_end) or (
            isinstance(expire_time, (int, float)) and expire_time > 0 and ts >= float(expire_time)
        )
        if expired_by_schedule:
            return {
                'status': 'broken_to_recover',
                'days': last_days,
                'state_code': 3,
                'level': 'expired',
                'update_time_ms': update_time_ms,
            }
        return {'status': 'unknown', 'days': 0, 'state_code': 0, 'level': '', 'update_time_ms': update_time_ms}

    state_code = _safe_int(matched.get('state'), 0)
    days = _safe_int(matched.get('days') or matched.get('real_days'), 0)
    level = str(matched.get('level') or '')
    level_low = level.lower()
    if state_code == 3 or 'to_recover' in level_low or 'broken' in level_low:
        status = 'broken_to_recover'
    elif state_code == 1 and not level_low.startswith('gray'):
        # 兼容抖音特殊火花皮肤/里程碑等级（如 purple/gold/super/big 等），不再局限于 normal 前缀
        status = 'already_renewed'
    elif state_code == 2:
        status = 'due'
    else:
        status = 'unknown'
    return {
        'status': status,
        'days': days,
        'state_code': state_code,
        'level': level,
        'update_time_ms': update_time_ms,
    }


def _today_str(now: float | None = None) -> str:
    ts = time.time() if now is None else now
    return datetime.fromtimestamp(ts, SHANGHAI_TZ).date().isoformat()


def load_streak_state(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink():
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return None


def _get_conv_record(state: dict[str, Any] | None, conv_id: str, today: str) -> dict[str, Any] | None:
    if not isinstance(state, dict):
        return None
    by_conv = state.get('by_conv')
    if isinstance(by_conv, dict):
        rec = by_conv.get(conv_id)
        if isinstance(rec, dict) and rec.get('date') == today and rec.get('conv_id') == conv_id:
            return rec
    if state.get('date') == today and state.get('conv_id') == conv_id:
        return state
    return None


@contextlib.contextmanager
def _state_file_lock(path: Path):
    """Cross-process exclusive advisory lock (fcntl.flock on Linux/POSIX)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(os, 'chmod'):
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    if fcntl is None:
        yield
        return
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


def save_streak_state(path: Path, record: dict[str, Any]) -> None:
    if path.is_symlink():
        raise ValueError('Refusing to overwrite symlink streak state file')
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


def _get_recover_approved_map(state: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(state, dict):
        return {}
    raw = state.get('recover_approved')
    if not isinstance(raw, dict):
        return {}
    return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}


def _is_recover_approved(state: dict[str, Any] | None, conv_id: str) -> bool:
    return conv_id in _get_recover_approved_map(state)


def _set_recover_approved(path: Path, conv_ids: list[tuple[str, str]], *, now: float) -> None:
    """持久化主人对已断火花会话的「确认继续续」授权，不影响今日防重账本。"""
    with _state_file_lock(path):
        existing = load_streak_state(path) or {}
        approved = _get_recover_approved_map(existing)
        for cid, title in conv_ids:
            approved[cid] = {'target': title, 'approved_at': int(now)}
        existing['recover_approved'] = approved
        save_streak_state(path, existing)


def _clear_recover_approved(path: Path, conv_id: str) -> None:
    """火花重新点亮后自动清除断火重续标记，恢复正常按日续火逻辑。"""
    with _state_file_lock(path):
        existing = load_streak_state(path)
        if not isinstance(existing, dict):
            return
        approved = _get_recover_approved_map(existing)
        if conv_id not in approved:
            return
        approved.pop(conv_id, None)
        existing['recover_approved'] = approved
        save_streak_state(path, existing)


def _save_conv_record(path: Path, record: dict[str, Any], *, multi: bool = False) -> None:
    with _state_file_lock(path):
        existing = load_streak_state(path) or {}
        approved = _get_recover_approved_map(existing)
        if not multi:
            out = dict(record)
            if approved:
                out['recover_approved'] = approved
            save_streak_state(path, out)
            return
        by_conv = dict(existing.get('by_conv')) if isinstance(existing.get('by_conv'), dict) else {}
        if existing.get('conv_id') and existing.get('date') and existing['conv_id'] not in by_conv:
            by_conv[existing['conv_id']] = {k: v for k, v in existing.items() if k not in ('by_conv', 'recover_approved')}
        by_conv[record['conv_id']] = record
        out_multi: dict[str, Any] = {'date': record['date'], 'by_conv': by_conv}
        if approved:
            out_multi['recover_approved'] = approved
        save_streak_state(path, out_multi)


class StreakCDPClient(Protocol):
    async def list_targets(self) -> list[dict[str, Any]]: ...
    async def evaluate(self, target: str | CDPTargetRef, expression: str) -> Any: ...
    async def click_point(self, target: str | CDPTargetRef, x: float, y: float) -> None: ...
    async def click_and_send_text(
        self, target: str | CDPTargetRef, x: float, y: float, text: str,
        *, expected_conv_id: str = '', expected_date: str = '',
    ) -> None: ...


@dataclass(frozen=True)
class StreakTargetConfig:
    conv_id: str
    owner_uid: str
    peer_sec_uid: str
    display_title: str
    state_file: Path
    auto_send_enabled: bool = False
    owner_sec_uid: str = ''
    not_before_date: str = ''
    verify_timeout_s: float = 12.0
    verify_interval_s: float = 1.5

    def validate(self) -> None:
        if not self.conv_id.strip() or not self.owner_uid.strip() or not self.peer_sec_uid.strip() or not self.display_title.strip():
            raise ValueError('Configure complete Douyin streak identity bindings (conv_id, owner_uid, peer_sec_uid, display_title)')


class DouyinStreakService:
    """Read-only inspection and strictly gated daily streak renewal for one approved target."""

    def __init__(
        self,
        cdp: StreakCDPClient,
        config: StreakTargetConfig,
        *,
        wall=time.time,
        multi_state: bool = False,
        verified_owner_sec_uid: str = '',
        lock: asyncio.Lock | None = None,
    ) -> None:
        config.validate()
        self._cdp = cdp
        self._cfg = config
        self._wall = wall
        self._multi_state = multi_state
        self._verified_owner_sec_uid = verified_owner_sec_uid.strip()
        self.last_owner_sec_uid = ''
        self.renamed_to = ''
        self._lock = lock if lock is not None else asyncio.Lock()

    def _base_view(self, *, status: str, message: str, days: int = 0, state_code: int = 0,
                   level: str = '', message_confirmed: bool = False, streak_confirmed: bool = False,
                   now: float | None = None) -> dict[str, Any]:
        ts = self._wall() if now is None else now
        return {
            'date': _today_str(ts),
            'target': self._cfg.display_title,
            'status': status if status in VALID_STREAK_STATUSES else 'unknown',
            'days': int(days),
            'state_code': int(state_code),
            'level': str(level)[:40],
            'message_confirmed': bool(message_confirmed),
            'streak_confirmed': bool(streak_confirmed),
            'auto_send_enabled': bool(self._cfg.auto_send_enabled),
            'checked_at': int(ts),
            'message': message[:360],
        }

    async def _probe_selected(self, target: str | CDPTargetRef) -> dict[str, Any]:
        raw = await self._cdp.evaluate(target, _STREAK_PROBE_SCRIPT)
        return raw if isinstance(raw, dict) else {'pageState': 'unavailable'}

    async def _ensure_target_selected(self, target: str | CDPTargetRef) -> dict[str, Any]:
        probe = await self._probe_selected(target)
        if probe.get('pageState') != 'authenticated':
            return probe
        owner_sec_satisfied = (
            not self._cfg.owner_sec_uid
            or self._verified_owner_sec_uid == self._cfg.owner_sec_uid
        )

        def _ready(p: dict[str, Any]) -> bool:
            return (
                p.get('convId') == self._cfg.conv_id
                and p.get('peerSecUid') == self._cfg.peer_sec_uid
                and p.get('headerCount') == 1
                and bool(str(p.get('headerTitle') or '').strip())
                and isinstance(p.get('editor'), dict)
                and (owner_sec_satisfied or bool(p.get('ownerSecUid')))
            )

        if _ready(probe):
            return probe

        located = await self._cdp.evaluate(target, _build_find_conv_item_script(self._cfg.conv_id))
        if isinstance(located, dict) and located.get('found') and isinstance(located.get('x'), (int, float)):
            if not located.get('selectedByDom'):
                await self._cdp.click_point(target, float(located['x']), float(located['y']))
            probed: dict[str, Any] = {'pageState': 'unavailable'}
            for delay in (0.4, 0.5, 0.7, 0.9, 1.2):
                await asyncio.sleep(delay)
                probed = await self._probe_selected(target)
                if _ready(probed):
                    return probed
            if located.get('selectedByDom') and not _ready(probed):
                await self._cdp.click_point(target, float(located['x']), float(located['y']))
                for delay in (0.5, 0.7, 1.0, 1.2):
                    await asyncio.sleep(delay)
                    probed = await self._probe_selected(target)
                    if _ready(probed):
                        return probed
            return probed
        return probe

    def _check_identity(self, probe: dict[str, Any], now: float) -> dict[str, Any] | None:
        page_state = probe.get('pageState')
        if page_state == 'login_required':
            return self._base_view(status='login_required', message='抖音已掉线，请先恢复登录', now=now)
        if page_state != 'authenticated':
            return self._base_view(status='unavailable', message='抖音消息页不可达或未加载完成', now=now)
        conv_id = str(probe.get('convId') or '')
        owner_uid = str(probe.get('ownerUid') or '')
        owner_sec_uid = str(probe.get('ownerSecUid') or '')
        if owner_sec_uid:
            self.last_owner_sec_uid = owner_sec_uid
        owner_matches = (
            owner_uid == self._cfg.owner_uid
            or _conv_contains_uid(conv_id, self._cfg.owner_uid)
        )
        if self._cfg.owner_sec_uid:
            if owner_sec_uid:
                if owner_sec_uid != self._cfg.owner_sec_uid:
                    return self._base_view(status='account_mismatch', message='当前登录的抖音账号与预期不符', now=now)
            elif self._verified_owner_sec_uid != self._cfg.owner_sec_uid:
                return self._base_view(status='unavailable', message='无法确认当前抖音账号安全标识，已停止', now=now)
        if not owner_uid and not conv_id:
            return self._base_view(status='unavailable', message='无法确认当前抖音登录账号', now=now)
        if not owner_matches:
            return self._base_view(status='account_mismatch', message='当前登录的抖音账号与预期不符', now=now)
        actual_title = str(probe.get('headerTitle') or '').strip()
        if (conv_id != self._cfg.conv_id
                or str(probe.get('peerSecUid') or '') != self._cfg.peer_sec_uid
                or probe.get('headerCount') != 1
                or not actual_title):
            return self._base_view(status='target_mismatch', message='未能唯一确认目标会话，已停止', now=now)
        if actual_title != self._cfg.display_title:
            self.renamed_to = actual_title
        return None

    async def inspect_status(self) -> dict[str, Any]:
        """Read-only inspection of login + bound conversation + today's streak state."""
        async with self._lock:
            now = self._wall()
            try:
                target = resolve_douyin_chat_target(await self._cdp.list_targets())
                if not target:
                    return self._base_view(status='unavailable', message='Fedora Chrome 中未找到唯一抖音消息标签页', now=now)
                probe = await self._probe_selected(target)
            except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
                return self._base_view(status='unavailable', message='无法连接 Fedora 抖音浏览器', now=now)

            err = self._check_identity(probe, now)
            if err is not None:
                return err

            now_probe = self._wall()
            streak = evaluate_streak_data(str(probe.get('consecutiveChatData') or ''), now=now_probe)
            today = _today_str(now_probe)
            saved_today = _get_conv_record(load_streak_state(self._cfg.state_file), self._cfg.conv_id, today)
            msg_ok = bool(saved_today and saved_today.get('message_confirmed'))
            streak_ok = streak['status'] == 'already_renewed' or bool(saved_today and saved_today.get('streak_confirmed'))

            if streak['status'] == 'already_renewed':
                msg = f"今日火花已续（{streak['days']} 天）"
                return self._base_view(
                    status='already_renewed', message=msg,
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    message_confirmed=msg_ok, streak_confirmed=True, now=now,
                )
            if saved_today and saved_today.get('status') in TERMINAL_ATTEMPT_STATUSES:
                return self._base_view(
                    status=str(saved_today.get('status')),
                    message=str(saved_today.get('message') or '今日已尝试发送过一次，不重复发送'),
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    message_confirmed=msg_ok, streak_confirmed=streak_ok, now=now,
                )
            if streak['status'] == 'due':
                msg = f"今日火花待续（当前 {streak['days']} 天）"
            elif streak['status'] == 'broken_to_recover':
                msg = f"火花已中断进入待重燃（{streak['days']} 天），不跨日补发"
            else:
                msg = '无法确认今日火花状态'
            return self._base_view(
                status=streak['status'], message=msg,
                days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                message_confirmed=msg_ok, streak_confirmed=streak_ok, now=now,
            )

    async def renew_once(self, *, manual: bool = False, expected_date: str | None = None) -> dict[str, Any]:
        """Run one strictly gated streak renewal attempt for today."""
        async with self._lock:
            now = self._wall()
            today = _today_str(now)
            if expected_date and today != expected_date:
                return self._base_view(
                    status='unavailable',
                    message='批次执行期间已跨北京时间自然日，已中止旧日目标',
                    now=now,
                )
            if not self._cfg.auto_send_enabled and not manual:
                return self._base_view(status='disabled', message='抖音自动续火花未启用', now=now)
            if self._cfg.not_before_date and today < self._cfg.not_before_date:
                return self._base_view(
                    status='scheduled_future',
                    message=f'已就绪，将于 {self._cfg.not_before_date} 起开始自动续火花（今日不发送）',
                    now=now,
                )

            saved = _get_conv_record(load_streak_state(self._cfg.state_file), self._cfg.conv_id, today)
            if saved and saved.get('status') in TERMINAL_ATTEMPT_STATUSES:
                return self._base_view(
                    status=str(saved['status']),
                    message=str(saved.get('message') or '今日已执行过一次尝试，不再重复发送'),
                    days=int(saved.get('days') or 0),
                    state_code=int(saved.get('state_code') or 0),
                    level=str(saved.get('level') or ''),
                    message_confirmed=bool(saved.get('message_confirmed')),
                    streak_confirmed=bool(saved.get('streak_confirmed')),
                    now=now,
                )

            try:
                target = resolve_douyin_chat_target(await self._cdp.list_targets())
                if not target:
                    return self._base_view(status='unavailable', message='Fedora Chrome 中未找到唯一抖音消息标签页', now=now)
                probe = await self._ensure_target_selected(target)
            except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
                return self._base_view(status='unavailable', message='无法连接 Fedora 抖音浏览器', now=now)

            err = self._check_identity(probe, now)
            if err is not None:
                return err

            now_probe = self._wall()
            if _today_str(now_probe) != today:
                return self._base_view(
                    status='unavailable',
                    message='执行期间已跨北京时间自然日，已中止旧日发送尝试',
                    now=now_probe,
                )
            streak = evaluate_streak_data(str(probe.get('consecutiveChatData') or ''), now=now_probe)
            state_snapshot = load_streak_state(self._cfg.state_file)
            recover_approved = _is_recover_approved(state_snapshot, self._cfg.conv_id)
            if streak['status'] == 'already_renewed':
                if recover_approved:
                    _clear_recover_approved(self._cfg.state_file, self._cfg.conv_id)
                return self._base_view(
                    status='already_renewed',
                    message=f"今日火花已续（{streak['days']} 天），无需发送",
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    streak_confirmed=True, now=now,
                )
            allow_recover_send = recover_approved and streak['status'] in ('broken_to_recover', 'unknown')
            if streak['status'] != 'due' and not allow_recover_send:
                msg = (
                    f"火花已中断待确认（回复 /douyin 确认续火花 {self._cfg.display_title} 后将继续自动续火）"
                    if streak['status'] == 'broken_to_recover'
                    else '今日火花状态不明确，已停止发送'
                )
                return self._base_view(
                    status=streak['status'], message=msg,
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    now=now,
                )

            editor = probe.get('editor')
            if not isinstance(editor, dict) or not isinstance(editor.get('x'), (int, float)):
                return self._base_view(
                    status='unavailable', message='未找到可见消息输入框，已停止发送',
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'], now=now,
                )
            if editor.get('obscured') is True:
                return self._base_view(
                    status='editor_obscured', message='检测到输入框被弹窗遮挡，已停止发送',
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'], now=now,
                )
            if editor.get('isEmpty') is not True:
                return self._base_view(
                    status='draft_not_empty', message='检测到输入框内有未发送草稿，已停止发送',
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'], now=now,
                )

            before_sort = str(probe.get('sortOrder') or '')
            before_update = streak['update_time_ms']
            before_msg_id = str(probe.get('lastMsgId') or '')
            before_msg_time = int(probe.get('lastMsgTime') or 0) if isinstance(probe.get('lastMsgTime'), (int, float)) else 0
            before_msg_dom = int(probe.get('msgDomCount') or 0) if isinstance(probe.get('msgDomCount'), (int, float)) else 0

            # 发送前复核会话身份与北京时间自然日（在写 attempting 账本之前完成异步探针，彻底消除 R3-19 竞态）
            try:
                pre_send_probe = await self._probe_selected(target)
                pre_mismatch = (
                    self._check_identity(pre_send_probe, self._wall())
                    if isinstance(pre_send_probe, dict)
                    else {'status': 'target_mismatch', 'message': '发送前会话探针异常'}
                )
            except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
                return self._base_view(
                    status='unavailable',
                    message='发送前复核会话状态失败，已中止发送',
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    now=self._wall(),
                )
            if pre_mismatch is not None:
                return self._base_view(
                    status=str(pre_mismatch.get('status') or 'target_mismatch'),
                    message=str(pre_mismatch.get('message') or '发送前会话切换，已中止发送'),
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    now=self._wall(),
                )
            # 复核最新探针中的编辑器可见性、未遮挡、空白与最新坐标（R5-02）
            pre_editor = pre_send_probe.get('editor') if isinstance(pre_send_probe, dict) else None
            if not isinstance(pre_editor, dict) or not isinstance(pre_editor.get('x'), (int, float)) or not isinstance(pre_editor.get('y'), (int, float)):
                return self._base_view(
                    status='unavailable', message='发送前未找到可见消息输入框，已停止发送',
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    now=self._wall(),
                )
            if pre_editor.get('obscured') is True:
                return self._base_view(
                    status='editor_obscured', message='发送前检测到输入框被遮挡，已停止发送',
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    now=self._wall(),
                )
            if pre_editor.get('isEmpty') is not True:
                return self._base_view(
                    status='draft_not_empty', message='发送前检测到输入框内已有草稿，已停止发送',
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    now=self._wall(),
                )
            editor = pre_editor
            if _today_str(self._wall()) != today:
                return self._base_view(
                    status='unavailable',
                    message='执行期间已跨北京时间自然日，已中止旧日发送尝试',
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    now=self._wall(),
                )
            # 用发送前最新探针刷新基线，避免发送前收到新消息造成 before_* 陈旧（R2-05）
            if isinstance(pre_send_probe, dict):
                pre_sort = str(pre_send_probe.get('sortOrder') or '')
                if pre_sort:
                    before_sort = pre_sort
                pre_mid = str(pre_send_probe.get('lastMsgId') or '')
                if pre_mid:
                    before_msg_id = pre_mid
                if isinstance(pre_send_probe.get('lastMsgTime'), (int, float)):
                    before_msg_time = max(before_msg_time, int(pre_send_probe['lastMsgTime']))
                if isinstance(pre_send_probe.get('msgDomCount'), (int, float)):
                    before_msg_dom = int(pre_send_probe['msgDomCount'])
                pre_streak = evaluate_streak_data(str(pre_send_probe.get('consecutiveChatData') or ''), now=self._wall())
                if pre_streak['update_time_ms'] > before_update:
                    before_update = pre_streak['update_time_ms']
                if pre_streak['status'] == 'already_renewed':
                    if recover_approved:
                        _clear_recover_approved(self._cfg.state_file, self._cfg.conv_id)
                    return self._base_view(
                        status='already_renewed',
                        message=f"发送前复核发现今日火花已续（{pre_streak['days']} 天），无需发送",
                        days=pre_streak['days'], state_code=pre_streak['state_code'], level=pre_streak['level'],
                        streak_confirmed=True, now=self._wall(),
                    )
                pre_allow_recover = recover_approved and pre_streak['status'] in ('broken_to_recover', 'unknown')
                if pre_streak['status'] != 'due' and not pre_allow_recover:
                    pre_msg = (
                        f"发送前复核发现火花已中断待确认（回复 /douyin 确认续火花 {self._cfg.display_title} 后将继续自动续火）"
                        if pre_streak['status'] == 'broken_to_recover'
                        else '发送前复核今日火花状态不明确，已停止发送'
                    )
                    return self._base_view(
                        status=pre_streak['status'],
                        message=pre_msg,
                        days=pre_streak['days'], state_code=pre_streak['state_code'], level=pre_streak['level'],
                        now=self._wall(),
                    )

            # Atomic cross-process claim-before-send gate.
            with _state_file_lock(self._cfg.state_file):
                if _today_str(self._wall()) != today:
                    return self._base_view(
                        status='unavailable',
                        message='落账前已跨北京时间自然日，已中止旧日发送尝试',
                        days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                        now=self._wall(),
                    )
                recheck = _get_conv_record(load_streak_state(self._cfg.state_file), self._cfg.conv_id, today)
                if recheck and recheck.get('status') in TERMINAL_ATTEMPT_STATUSES:
                    return self._base_view(
                        status=str(recheck['status']),
                        message=str(recheck.get('message') or '今日已执行过一次尝试，不再重复发送'),
                        days=int(recheck.get('days') or 0),
                        state_code=int(recheck.get('state_code') or 0),
                        level=str(recheck.get('level') or ''),
                        message_confirmed=bool(recheck.get('message_confirmed')),
                        streak_confirmed=bool(recheck.get('streak_confirmed')),
                        now=now,
                    )
                attempt_record = {
                    'date': today,
                    'conv_id': self._cfg.conv_id,
                    'owner_uid': self._cfg.owner_uid,
                    'target': self._cfg.display_title,
                    'status': 'attempting',
                    'days': streak['days'],
                    'state_code': streak['state_code'],
                    'level': streak['level'],
                    'message_confirmed': False,
                    'streak_confirmed': False,
                    'attempt_at': int(now),
                    'message': '正在执行今日续火花发送尝试',
                }
                existing = load_streak_state(self._cfg.state_file) or {}
                approved_map = _get_recover_approved_map(existing)
                if not self._multi_state:
                    out_single = dict(attempt_record)
                    if approved_map:
                        out_single['recover_approved'] = approved_map
                    save_streak_state(self._cfg.state_file, out_single)
                else:
                    by_conv = dict(existing.get('by_conv')) if isinstance(existing.get('by_conv'), dict) else {}
                    if existing.get('conv_id') and existing.get('date') and existing['conv_id'] not in by_conv:
                        by_conv[existing['conv_id']] = {k: v for k, v in existing.items() if k not in ('by_conv', 'recover_approved')}
                    by_conv[self._cfg.conv_id] = attempt_record
                    out_multi: dict[str, Any] = {'date': today, 'by_conv': by_conv}
                    if approved_map:
                        out_multi['recover_approved'] = approved_map
                    save_streak_state(self._cfg.state_file, out_multi)

            from botheart.douyin_recovery_chrome import MidnightCrossedBeforePublish, PreSendAbortedError
            try:
                # 强制要求传入 expected_conv_id 与 expected_date，将身份与跨午夜守卫贯通至最终原子发布（R3-02 / R4-11）
                await self._cdp.click_and_send_text(
                    target, float(editor['x']), float(editor['y']), FIXED_RENEW_TEXT,
                    expected_conv_id=self._cfg.conv_id,
                    expected_date=today,
                )
            except MidnightCrossedBeforePublish:
                attempt_record.update(status='unavailable', message='发布前已跨北京时间自然日，已确认未发送并中止旧日任务')
                _save_conv_record(self._cfg.state_file, attempt_record, multi=self._multi_state)
                return self._base_view(
                    status='unavailable', message=attempt_record['message'],
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    now=self._wall(),
                )
            except PreSendAbortedError as exc:
                # 严格在键入/发布前中止（零发送副作用）：草稿/遮挡保留真实状态避免无效重试，其他瞬态回退为 unavailable
                err_text = str(exc)
                if 'draft_not_empty' in err_text:
                    abort_status = 'draft_not_empty'
                    abort_msg = '发送前检测到输入框内有未发送草稿，已停止发送'
                elif 'editor_obscured' in err_text:
                    abort_status = 'editor_obscured'
                    abort_msg = '发送前检测到输入框被遮挡，已停止发送'
                else:
                    abort_status = 'unavailable'
                    abort_msg = f'发送前校验未就绪（确认未发送，将自动重试）：{exc}'
                attempt_record.update(status=abort_status, message=abort_msg)
                _save_conv_record(self._cfg.state_file, attempt_record, multi=self._multi_state)
                return self._base_view(
                    status=abort_status, message=attempt_record['message'],
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    now=self._wall(),
                )
            except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
                attempt_record.update(status='uncertain', message='发送指令执行中断或会话发生切换，结果未知，不自动补发')
                _save_conv_record(self._cfg.state_file, attempt_record, multi=self._multi_state)
                return self._base_view(
                    status='uncertain', message=attempt_record['message'],
                    days=streak['days'], state_code=streak['state_code'], level=streak['level'],
                    now=self._wall(),
                )

            deadline = time.monotonic() + self._cfg.verify_timeout_s
            msg_confirmed = False
            msg_confirmed_at: float | None = None
            streak_confirmed = False
            leftover_single_one = False
            latest_streak = streak

            while True:
                await asyncio.sleep(self._cfg.verify_interval_s)
                try:
                    after = await self._probe_selected(target)
                except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
                    after = {}
                if isinstance(after, dict) and after.get('pageState') == 'authenticated' and self._check_identity(after, self._wall()) is None:
                    after_ed = after.get('editor')
                    after_sort = str(after.get('sortOrder') or '')
                    after_msg_id = str(after.get('lastMsgId') or '')
                    after_msg_time = int(after.get('lastMsgTime') or 0) if isinstance(after.get('lastMsgTime'), (int, float)) else 0
                    after_msg_dom = int(after.get('msgDomCount') or 0) if isinstance(after.get('msgDomCount'), (int, float)) else 0
                    latest_streak = evaluate_streak_data(str(after.get('consecutiveChatData') or ''), now=self._wall())
                    leftover_single_one = isinstance(after_ed, dict) and after_ed.get('isSingleOne') is True
                    delivery_signal = (
                        (bool(after_sort) and after_sort != before_sort)
                        or (latest_streak['update_time_ms'] > before_update)
                        or (bool(after_msg_id) and after_msg_id != before_msg_id)
                        or (after_msg_time > before_msg_time > 0)
                        or (after_msg_dom > before_msg_dom)
                    )
                    if isinstance(after_ed, dict) and after_ed.get('isEmpty') is True and delivery_signal:
                        if not msg_confirmed:
                            msg_confirmed = True
                            msg_confirmed_at = time.monotonic()
                    if latest_streak['status'] == 'already_renewed':
                        streak_confirmed = True
                        msg_confirmed = True
                        break
                now_mono = time.monotonic()
                if now_mono >= deadline:
                    break
                # 消息已确认发出后再多等最多 3s 看火花是否即时翻亮，不必死等满 12s（R1-02）
                if msg_confirmed and msg_confirmed_at is not None and (now_mono - msg_confirmed_at) >= min(3.0, max(self._cfg.verify_interval_s, 1.5)):
                    break

            if streak_confirmed:
                if recover_approved:
                    _clear_recover_approved(self._cfg.state_file, self._cfg.conv_id)
                final_status = 'renewed_confirmed'
                final_msg = f"已发送「1」，当日火花已确认点亮（{latest_streak['days']} 天）"
            elif msg_confirmed:
                final_status = 'sent_confirmed'
                if allow_recover_send:
                    final_msg = f"已按确认发送「1」尝试重燃/重建火花，等待对方回复点亮（同日不再重发）"
                else:
                    final_msg = f"已发送「1」且页面已确认发出，当日火花尚未翻亮（可能需对方回复，当前 {latest_streak['days']} 天；同日不再重发）"
            else:
                final_status = 'uncertain'
                if leftover_single_one:
                    final_msg = '已触发发送但页面未确认发出且输入框残留「1」，同日不自动补发，请人工核对'
                else:
                    final_msg = '已触发发送但页面确认超时，结果不明，同日不自动补发'

            attempt_record.update(
                status=final_status,
                days=latest_streak['days'],
                state_code=latest_streak['state_code'],
                level=latest_streak['level'],
                message_confirmed=msg_confirmed,
                streak_confirmed=streak_confirmed,
                message=final_msg,
            )
            _save_conv_record(self._cfg.state_file, attempt_record, multi=self._multi_state)
            return self._base_view(
                status=final_status, message=final_msg,
                days=latest_streak['days'], state_code=latest_streak['state_code'], level=latest_streak['level'],
                message_confirmed=msg_confirmed, streak_confirmed=streak_confirmed, now=self._wall(),
            )


    async def heal_browser(self, *, force_reload: bool = False) -> dict[str, Any]:
        """Safely heal duplicate/missing/stale Douyin /chat tabs (never signs out or sends)."""
        async with self._lock:
            now = self._wall()
            try:
                info = await heal_douyin_chat_targets(self._cdp, force_reload=force_reload)
                if info.get('created_tab') or info.get('reloaded'):
                    for _ in range(8):
                        await asyncio.sleep(1.0)
                        t = resolve_douyin_chat_target(await self._cdp.list_targets())
                        if t:
                            p = await self._probe_selected(t)
                            if p.get('pageState') in ('authenticated', 'login_required'):
                                break
            except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
                return self._base_view(status='unavailable', message='浏览器自愈失败：无法连接 Fedora Chrome', now=now)
            return self._base_view(
                status='already_renewed' if info.get('healed') else 'due',
                message=(
                    f"浏览器自愈完成（原标签 {info['chat_tabs_before']}，关重 {info['closed_duplicates']}，"
                    f"新建={info['created_tab']}，刷新={info['reloaded']}）"
                ),
                now=now,
            )

    async def health_check(self) -> dict[str, Any]:
        return await self.inspect_status()

    async def confirm_recover(self, *, target_query: str = '') -> dict[str, Any]:
        """主人明确确认已断火花继续续后，记录授权并立即尝试今日续火。"""
        q = _strip_days_suffix(target_query)
        if q and q.lower() not in ('all', '全部') and q != self._cfg.display_title and q not in self._cfg.display_title:
            return self._base_view(
                status='target_mismatch',
                message=f'未匹配到已配置会话「{q}」（当前仅配置 {self._cfg.display_title}）',
            )
        _set_recover_approved(self._cfg.state_file, [(self._cfg.conv_id, self._cfg.display_title)], now=self._wall())
        res = await self.renew_once(manual=True)
        res['confirmed_recover_targets'] = [self._cfg.display_title]
        return res


class MultiDouyinStreakService:
    """Strictly allowlisted multi-conversation streak renewal with per-target daily isolation."""

    def __init__(
        self,
        cdp: StreakCDPClient,
        targets: list[StreakTargetConfig],
        *,
        state_file: Path,
        auto_send_enabled: bool = False,
        not_before_date: str = '',
        between_targets_s: float = 1.5,
        wall=time.time,
        lock: asyncio.Lock | None = None,
    ) -> None:
        if not targets:
            raise ValueError('Configure at least one Douyin streak target')
        for t in targets:
            t.validate()
        self._cdp = cdp
        self._targets = list(targets)
        self._state_file = state_file
        self._auto_send_enabled = auto_send_enabled
        self._not_before_date = not_before_date.strip()
        self._between_targets_s = max(0.0, between_targets_s)
        self._wall = wall
        self._lock = lock if lock is not None else asyncio.Lock()

    async def _probe_page_state(self) -> str:
        """轻量探测 /chat 页面登录态（不滚列表），用于 heal_reload 刷新等待（R1-03）。"""
        try:
            targets = await self._cdp.list_targets()
            target = resolve_douyin_chat_target(targets)
            if not target:
                return 'unavailable'
            raw = await self._cdp.evaluate(target, _STREAK_PROBE_SCRIPT)
        except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
            return 'unavailable'
        return str(raw.get('pageState') or 'unavailable') if isinstance(raw, dict) else 'unavailable'

    async def _scan_list(self) -> tuple[str, dict[str, Any], str, int]:
        try:
            targets = await self._cdp.list_targets()
            chat_tabs = len(list_douyin_chat_targets(targets))
            target = resolve_douyin_chat_target(targets)
            if not target:
                return 'unavailable', {}, '', chat_tabs
            raw = await self._cdp.evaluate(target, _LIST_STREAKS_SCRIPT)
        except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
            return 'unavailable', {}, '', -1
        if not isinstance(raw, dict):
            return 'unavailable', {}, '', chat_tabs
        state = str(raw.get('pageState') or 'unavailable')
        items = raw.get('items') if isinstance(raw.get('items'), dict) else {}
        owner_sec_uid = str(raw.get('ownerSecUid') or '').strip()
        return state, items, owner_sec_uid, chat_tabs

    async def heal_browser(self, *, force_reload: bool = False) -> dict[str, Any]:
        """Safely heal duplicate/missing/stale Douyin /chat tabs without ever signing out or sending."""
        async with self._lock:
            now = self._wall()
            today = _today_str(now)
            try:
                info = await heal_douyin_chat_targets(self._cdp, force_reload=force_reload)
                if info.get('created_tab') or info.get('reloaded'):
                    for _ in range(8):
                        await asyncio.sleep(1.0)
                        st = await self._probe_page_state()
                        if st in ('authenticated', 'login_required'):
                            break
                targets_after = await self._cdp.list_targets()
                chat_tabs_after = len(list_douyin_chat_targets(targets_after))
            except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError):
                return {
                    'date': today, 'target': f'{len(self._targets)} 个火花会话',
                    'status': 'unavailable', 'days': 0, 'state_code': 0, 'level': '',
                    'message_confirmed': False, 'streak_confirmed': False,
                    'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(now),
                    'chat_tabs': 0, 'healed': False,
                    'message': '浏览器自愈失败：无法连接 Fedora Chrome',
                }
            detail = (
                f"浏览器自愈完成：原 /chat 标签 {info['chat_tabs_before']} 个 → 现 {chat_tabs_after} 个"
                f"（关闭重复 {info['closed_duplicates']}，新建={info['created_tab']}，刷新={info['reloaded']}）"
            )
            return {
                'date': today, 'target': f'{len(self._targets)} 个火花会话',
                'status': 'already_renewed' if chat_tabs_after == 1 else 'unavailable',
                'days': 0, 'state_code': 0, 'level': '',
                'message_confirmed': False, 'streak_confirmed': False,
                'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(self._wall()),
                'chat_tabs': chat_tabs_after, 'healed': bool(info.get('healed')),
                'message': detail[:360],
            }

    async def inspect_status(self) -> dict[str, Any]:
        """Purely read-only summary across all allowlisted streak targets (zero clicks)."""
        async with self._lock:
            now = self._wall()
            today = _today_str(now)
            page_state, scanned, page_owner_sec_uid, chat_tabs = await self._scan_list()
            if page_state == 'login_required':
                return {
                    'date': today, 'target': f'{len(self._targets)} 个火花会话',
                    'status': 'login_required', 'days': 0, 'state_code': 0, 'level': '',
                    'message_confirmed': False, 'streak_confirmed': False,
                    'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(now),
                    'chat_tabs': max(0, chat_tabs), 'due_targets': [], 'unreplied_targets': [],
                    'message': '抖音已掉线，请先恢复登录',
                }
            if page_state != 'authenticated':
                tab_hint = (
                    '（无法连接 Fedora Chrome CDP）'
                    if chat_tabs < 0 else
                    f'（检测到 {chat_tabs} 个 /chat 标签页，需唯一标签）'
                    if chat_tabs > 1 else
                    '（未找到 /chat 标签页）'
                    if chat_tabs == 0 else ''
                )
                return {
                    'date': today, 'target': f'{len(self._targets)} 个火花会话',
                    'status': 'unavailable', 'days': 0, 'state_code': 0, 'level': '',
                    'message_confirmed': False, 'streak_confirmed': False,
                    'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(now),
                    'chat_tabs': max(0, chat_tabs), 'due_targets': [], 'unreplied_targets': [],
                    'message': f'无法读取 Fedora 抖音消息列表{tab_hint}',
                }
            expected_owner_sec = self._targets[0].owner_sec_uid
            if expected_owner_sec and page_owner_sec_uid and page_owner_sec_uid != expected_owner_sec:
                return {
                    'date': today, 'target': f'{len(self._targets)} 个火花会话',
                    'status': 'account_mismatch', 'days': 0, 'state_code': 0, 'level': '',
                    'message_confirmed': False, 'streak_confirmed': False,
                    'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(now),
                    'chat_tabs': max(0, chat_tabs), 'due_targets': [], 'unreplied_targets': [],
                    'message': '当前登录的抖音账号与预期不符',
                }

            state_store = load_streak_state(self._state_file)
            renewed_n = 0
            due_names: list[str] = []
            sent_names: list[str] = []
            broken_names: list[str] = []
            confirmed_recover_names: list[str] = []
            problem_names: list[str] = []
            other_names: list[str] = []
            midnight_crossed = _today_str(self._wall()) != today
            max_days = 0
            if not midnight_crossed:
                for cfg in self._targets:
                    if _today_str(self._wall()) != today:
                        midnight_crossed = True
                        break
                    entry = scanned.get(cfg.conv_id)
                    st = evaluate_streak_data(str(entry.get('consecutiveChatData') or ''), now=now) if isinstance(entry, dict) else {'status': 'unknown', 'days': 0}
                    max_days = max(max_days, int(st.get('days') or 0))
                    saved = _get_conv_record(state_store, cfg.conv_id, today)
                    recover_ok = _is_recover_approved(state_store, cfg.conv_id)
                    if recover_ok:
                        confirmed_recover_names.append(cfg.display_title)
                    if st['status'] == 'already_renewed' or (saved and saved.get('status') == 'renewed_confirmed'):
                        renewed_n += 1
                        if st['status'] == 'already_renewed' and recover_ok:
                            _clear_recover_approved(self._state_file, cfg.conv_id)
                    elif saved and saved.get('status') == 'sent_confirmed':
                        sent_names.append(f"{cfg.display_title}({st.get('days', 0)}天)")
                    elif saved and saved.get('status') in TERMINAL_ATTEMPT_STATUSES:
                        problem_names.append(f"{cfg.display_title}({saved.get('status')})")
                    elif st['status'] == 'due':
                        due_names.append(f"{cfg.display_title}({st.get('days', 0)}天)")
                    elif st['status'] == 'broken_to_recover':
                        if recover_ok:
                            due_names.append(f"{cfg.display_title}(断火重续)")
                        else:
                            broken_names.append(f"{cfg.display_title}({st.get('days', 0)}天)")
                    elif recover_ok:
                        due_names.append(f"{cfg.display_title}(重建中)")
                    else:
                        other_names.append(cfg.display_title)

            if midnight_crossed:
                return {
                    'date': today, 'target': f'{len(self._targets)} 个火花会话',
                    'status': 'unavailable', 'days': max_days, 'state_code': 0, 'level': '',
                    'message_confirmed': False, 'streak_confirmed': False,
                    'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(self._wall()),
                    'chat_tabs': max(0, chat_tabs), 'due_targets': [], 'unreplied_targets': [],
                    'message': '查询期间已跨北京时间自然日，请重试',
                }

            if self._not_before_date and today < self._not_before_date:
                status = 'scheduled_future'
                detail = f"已纳管 {len(self._targets)} 个会话：今日已续 {renewed_n} 个"
                if due_names:
                    detail += f"，待续 {len(due_names)} 个（{'、'.join(due_names[:4])}）"
                detail += f"；将于 {self._not_before_date} 起自动发送，今日不发"
            elif problem_names:
                status = 'uncertain'
                detail = f"{len(self._targets)} 个会话：已续 {renewed_n}，异常 {len(problem_names)}（{'、'.join(problem_names[:4])}）"
                if due_names:
                    detail += f"，待续 {len(due_names)}（{'、'.join(due_names[:4])}）"
                if broken_names:
                    detail += f"，已断待确认 {len(broken_names)}（{'、'.join(broken_names[:4])}）"
            elif due_names:
                status = 'due'
                detail = f"{len(self._targets)} 个会话：已续 {renewed_n}，待续 {len(due_names)}（{'、'.join(due_names[:5])}）"
                if broken_names:
                    detail += f"，已断待确认 {len(broken_names)}（{'、'.join(broken_names[:3])}）"
            elif broken_names:
                status = 'broken_to_recover'
                detail = (
                    f"{len(self._targets)} 个会话：已续 {renewed_n}，已断待确认 {len(broken_names)}"
                    f"（{'、'.join(broken_names[:5])}，回复 /douyin 确认续火花 即可继续续）"
                )
            elif sent_names:
                status = 'sent_confirmed'
                detail = f"{len(self._targets)} 个会话：已续 {renewed_n}，已发待对方回复 {len(sent_names)}（{'、'.join(sent_names[:5])}）"
            else:
                status = 'already_renewed' if renewed_n == len(self._targets) else 'unknown'
                detail = f"{len(self._targets)} 个会话：今日全部已续（{renewed_n}/{len(self._targets)}）" if status == 'already_renewed' else f"{len(self._targets)} 个会话：已续 {renewed_n}，未识别 {len(other_names)}"

            return {
                'date': today,
                'target': f'{len(self._targets)} 个火花会话',
                'status': status,
                'days': max_days,
                'state_code': 1 if status == 'already_renewed' else 2 if status == 'due' else 3 if status == 'broken_to_recover' else 0,
                'level': '',
                'message_confirmed': bool(sent_names or renewed_n == len(self._targets)),
                'streak_confirmed': renewed_n == len(self._targets),
                'auto_send_enabled': self._auto_send_enabled,
                'checked_at': int(now),
                'chat_tabs': max(0, chat_tabs),
                'due_targets': due_names[:12],
                'unreplied_targets': sent_names[:12],
                'broken_targets': broken_names[:12],
                'confirmed_recover_targets': confirmed_recover_names[:12],
                'message': detail[:360],
            }

    async def health_check(self) -> dict[str, Any]:
        """Detailed read-only diagnostics for /douyin check."""
        return await self.inspect_status()

    async def confirm_recover(self, *, target_query: str = '') -> dict[str, Any]:
        """主人明确确认已断火花继续续：支持单个昵称（精准或唯一模糊匹配）或 全部/all/留空（仅匹配真实已断会话，绝不兜底全量授权）。"""
        async with self._lock:
            now = self._wall()
            today = _today_str(now)
            q = _strip_days_suffix(target_query)
            matched: list[StreakTargetConfig] = []
            if not q or q.lower() in ('all', '全部'):
                page_state, scanned, page_owner_sec_uid, _ = await self._scan_list()
                if page_state == 'login_required':
                    return {
                        'date': today, 'target': f'{len(self._targets)} 个火花会话',
                        'status': 'login_required', 'days': 0, 'state_code': 0, 'level': '',
                        'message_confirmed': False, 'streak_confirmed': False,
                        'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(now),
                        'message': '抖音已掉线，无法确认断火会话，请先恢复登录',
                    }
                if page_state != 'authenticated':
                    return {
                        'date': today, 'target': f'{len(self._targets)} 个火花会话',
                        'status': 'unavailable', 'days': 0, 'state_code': 0, 'level': '',
                        'message_confirmed': False, 'streak_confirmed': False,
                        'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(now),
                        'message': '无法读取 Fedora 抖音消息列表，未写入任何断火确认授权',
                    }
                expected_owner_sec = self._targets[0].owner_sec_uid
                if expected_owner_sec and page_owner_sec_uid and page_owner_sec_uid != expected_owner_sec:
                    return {
                        'date': today, 'target': f'{len(self._targets)} 个火花会话',
                        'status': 'account_mismatch', 'days': 0, 'state_code': 0, 'level': '',
                        'message_confirmed': False, 'streak_confirmed': False,
                        'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(now),
                        'message': '当前登录的抖音账号与预期不符，未写入断火确认授权',
                    }
                state_snap = load_streak_state(self._state_file)
                for cfg in self._targets:
                    entry = scanned.get(cfg.conv_id)
                    st = evaluate_streak_data(str(entry.get('consecutiveChatData') or ''), now=now) if isinstance(entry, dict) else {'status': 'unknown'}
                    if st['status'] == 'broken_to_recover' or (
                        st['status'] == 'unknown' and _is_recover_approved(state_snap, cfg.conv_id)
                    ):
                        matched.append(cfg)
                if not matched:
                    return {
                        'date': today,
                        'target': f'{len(self._targets)} 个火花会话',
                        'status': 'already_renewed',
                        'days': 0,
                        'state_code': 1,
                        'level': '',
                        'message_confirmed': False,
                        'streak_confirmed': False,
                        'auto_send_enabled': self._auto_send_enabled,
                        'checked_at': int(now),
                        'confirmed_recover_targets': [],
                        'message': '当前没有处于已断待确认状态的会话，无需确认续火花',
                    }
            else:
                exact = [cfg for cfg in self._targets if cfg.display_title == q]
                if exact:
                    matched = exact
                else:
                    fuzzy = [cfg for cfg in self._targets if q in cfg.display_title]
                    if len(fuzzy) > 1:
                        cand = '、'.join(c.display_title for c in fuzzy[:8])
                        return {
                            'date': today,
                            'target': f'{len(self._targets)} 个火花会话',
                            'status': 'target_mismatch',
                            'days': 0,
                            'state_code': 0,
                            'level': '',
                            'message_confirmed': False,
                            'streak_confirmed': False,
                            'auto_send_enabled': self._auto_send_enabled,
                            'checked_at': int(now),
                            'message': f'「{q}」同时命中多个会话（{cand}），请提供更精确的昵称',
                        }
                    matched = fuzzy

            if not matched:
                known = '、'.join(c.display_title for c in self._targets[:8])
                return {
                    'date': today,
                    'target': f'{len(self._targets)} 个火花会话',
                    'status': 'target_mismatch',
                    'days': 0,
                    'state_code': 0,
                    'level': '',
                    'message_confirmed': False,
                    'streak_confirmed': False,
                    'auto_send_enabled': self._auto_send_enabled,
                    'checked_at': int(now),
                    'message': f'未找到匹配会话「{q}」（当前已纳管：{known}）',
                }

            _set_recover_approved(
                self._state_file,
                [(c.conv_id, c.display_title) for c in matched],
                now=now,
            )
            only_ids = {c.conv_id for c in matched}
            res = await self._renew_once_locked(manual=True, only_conv_ids=only_ids)
            res['confirmed_recover_targets'] = [c.display_title for c in matched[:12]]
            return res

    async def renew_once(self, *, manual: bool = False, only_conv_ids: set[str] | None = None) -> dict[str, Any]:
        """Check all allowlisted targets (or a confirmed subset) and send at most once per due target per day."""
        async with self._lock:
            return await self._renew_once_locked(manual=manual, only_conv_ids=only_conv_ids)

    async def _renew_once_locked(self, *, manual: bool = False, only_conv_ids: set[str] | None = None) -> dict[str, Any]:
        now = self._wall()
        today = _today_str(now)
        active_targets = [c for c in self._targets if only_conv_ids is None or c.conv_id in only_conv_ids]
        target_label = f'{len(active_targets)} 个火花会话'
        if not self._auto_send_enabled and not manual:
            return {
                'date': today, 'target': target_label,
                'status': 'disabled', 'days': 0, 'state_code': 0, 'level': '',
                'message_confirmed': False, 'streak_confirmed': False,
                'auto_send_enabled': False, 'checked_at': int(now),
                'message': '抖音自动续火花未启用',
            }
        if self._not_before_date and today < self._not_before_date:
            return {
                'date': today, 'target': target_label,
                'status': 'scheduled_future', 'days': 0, 'state_code': 0, 'level': '',
                'message_confirmed': False, 'streak_confirmed': False,
                'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(now),
                'message': f'已纳管 {len(active_targets)} 个火花会话，将于 {self._not_before_date} 起自动续火花（今日不发）',
            }

        page_state, scanned, page_owner_sec_uid, chat_tabs = await self._scan_list()
        if page_state == 'login_required':
            return {
                'date': today, 'target': target_label,
                'status': 'login_required', 'days': 0, 'state_code': 0, 'level': '',
                'message_confirmed': False, 'streak_confirmed': False,
                'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(now),
                'message': '抖音已掉线，请先恢复登录',
            }
        if page_state != 'authenticated':
            return {
                'date': today, 'target': target_label,
                'status': 'unavailable', 'days': 0, 'state_code': 0, 'level': '',
                'message_confirmed': False, 'streak_confirmed': False,
                'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(now),
                'message': '无法连接 Fedora 抖音消息页',
            }

        expected_owner_sec = self._targets[0].owner_sec_uid
        verified_owner_sec = ''
        if expected_owner_sec and page_owner_sec_uid:
            if page_owner_sec_uid != expected_owner_sec:
                return {
                    'date': today, 'target': target_label,
                    'status': 'account_mismatch', 'days': 0, 'state_code': 0, 'level': '',
                    'message_confirmed': False, 'streak_confirmed': False,
                    'auto_send_enabled': self._auto_send_enabled, 'checked_at': int(now),
                    'message': '当前登录的抖音账号与预期不符',
                }
            verified_owner_sec = page_owner_sec_uid

        already_n = 0
        renewed_names: list[str] = []
        sent_names: list[str] = []
        broken_names: list[str] = []
        problem_notes: list[str] = []
        retryable_notes: list[str] = []
        renamed_notes: list[str] = []
        deferred_retry: list[StreakTargetConfig] = []
        account_mismatch = False
        midnight_aborted = False
        max_days = 0
        did_send = False

        async def _run_target(cfg: StreakTargetConfig, *, allow_defer: bool) -> None:
            nonlocal already_n, max_days, did_send, verified_owner_sec, account_mismatch, midnight_aborted
            if did_send and self._between_targets_s > 0:
                await asyncio.sleep(self._between_targets_s)
            if _today_str(self._wall()) != today:
                midnight_aborted = True
                return
            single = DouyinStreakService(
                self._cdp, cfg, wall=self._wall, multi_state=True,
                verified_owner_sec_uid=verified_owner_sec,
            )
            res = await single.renew_once(manual=manual, expected_date=today)
            if single.renamed_to:
                renamed_notes.append(f"{cfg.display_title}→{single.renamed_to}")
            if single.last_owner_sec_uid:
                if cfg.owner_sec_uid and single.last_owner_sec_uid != cfg.owner_sec_uid:
                    account_mismatch = True
                elif cfg.owner_sec_uid and single.last_owner_sec_uid == cfg.owner_sec_uid:
                    verified_owner_sec = single.last_owner_sec_uid
            max_days = max(max_days, int(res.get('days') or 0))
            st = str(res.get('status') or 'unavailable')
            if st == 'account_mismatch':
                account_mismatch = True
                problem_notes.append(f"{cfg.display_title}:账号不符")
            elif st == 'already_renewed':
                already_n += 1
            elif st == 'renewed_confirmed':
                renewed_names.append(cfg.display_title)
                did_send = True
            elif st == 'sent_confirmed':
                sent_names.append(cfg.display_title)
                did_send = True
            elif st == 'draft_not_empty':
                problem_notes.append(f"{cfg.display_title}:有草稿")
            elif st == 'broken_to_recover':
                broken_names.append(cfg.display_title)
                problem_notes.append(f"{cfg.display_title}:已断待确认")
            elif st in ('unavailable', 'target_mismatch', 'editor_obscured'):
                if allow_defer:
                    deferred_retry.append(cfg)
                else:
                    note = f"{cfg.display_title}:{st}"
                    problem_notes.append(note)
                    retryable_notes.append(note)
            else:
                problem_notes.append(f"{cfg.display_title}:{st}")

        for cfg in active_targets:
            if _today_str(self._wall()) != today:
                midnight_aborted = True
                break
            entry = scanned.get(cfg.conv_id)
            if isinstance(entry, dict):
                pre = evaluate_streak_data(str(entry.get('consecutiveChatData') or ''), now=now)
                max_days = max(max_days, int(pre.get('days') or 0))
                if pre['status'] == 'already_renewed':
                    if _is_recover_approved(load_streak_state(self._state_file), cfg.conv_id):
                        _clear_recover_approved(self._state_file, cfg.conv_id)
                    already_n += 1
                    continue
            saved = _get_conv_record(load_streak_state(self._state_file), cfg.conv_id, today)
            if saved and saved.get('status') in TERMINAL_ATTEMPT_STATUSES:
                if saved.get('status') == 'renewed_confirmed':
                    renewed_names.append(cfg.display_title)
                elif saved.get('status') == 'sent_confirmed':
                    sent_names.append(cfg.display_title)
                else:
                    problem_notes.append(f"{cfg.display_title}:结果不明")
                continue
            await _run_target(cfg, allow_defer=True)
            if account_mismatch:
                break

        # 最多 2 轮自动延迟重试（应对首次切换会话/聚焦慢/瞬态遮挡，避免用户手动再续）
        for retry_round in range(2):
            if not deferred_retry or account_mismatch or midnight_aborted:
                break
            batch = list(deferred_retry)
            deferred_retry.clear()
            if retry_round == 1 and self._between_targets_s > 0:
                await asyncio.sleep(min(2.0, self._between_targets_s))
            for cfg in batch:
                if _today_str(self._wall()) != today:
                    midnight_aborted = True
                    break
                await _run_target(cfg, allow_defer=(retry_round == 0))
                if account_mismatch:
                    break

        parts = []
        if renewed_names:
            parts.append(f"新续点亮 {len(renewed_names)}（{'、'.join(renewed_names[:4])}）")
        if sent_names:
            parts.append(f"已发「1」待回复 {len(sent_names)}（{'、'.join(sent_names[:4])}）")
        if already_n:
            parts.append(f"原已续 {already_n}")
        if broken_names:
            parts.append(f"已断待确认 {len(broken_names)}（{'、'.join(broken_names[:4])}，回复 /douyin 确认续火花 可继续续）")
        other_problems = [n for n in problem_notes if not n.endswith(':已断待确认')]
        if other_problems:
            parts.append(f"未发 {len(other_problems)}（{'、'.join(other_problems[:4])}）")
        if midnight_aborted:
            parts.append("跨零点中止剩余会话")
        if renamed_notes:
            parts.append(f"改名 {len(renamed_notes)}（{'、'.join(renamed_notes[:3])}）")
        summary = f"共 {len(active_targets)} 个会话：" + "；".join(parts)

        if account_mismatch:
            overall = 'account_mismatch'
        elif midnight_aborted:
            overall = 'unavailable'
        elif retryable_notes:
            overall = 'due'
        elif other_problems:
            overall = 'uncertain'
        elif broken_names:
            overall = 'broken_to_recover'
        elif renewed_names and not sent_names:
            overall = 'renewed_confirmed'
        elif sent_names or renewed_names:
            overall = 'sent_confirmed'
        elif already_n == len(active_targets):
            overall = 'already_renewed'
        else:
            overall = 'uncertain'

        state_code = (
            1 if overall in ('already_renewed', 'renewed_confirmed')
            else 3 if overall == 'broken_to_recover'
            else 2 if overall == 'due'
            else 0
        )
        return {
            'date': today,
            'target': target_label,
            'status': overall,
            'days': max_days,
            'state_code': state_code,
            'level': '',
            'message_confirmed': bool((renewed_names or sent_names or already_n == len(active_targets)) and not problem_notes and not midnight_aborted),
            'streak_confirmed': overall in ('already_renewed', 'renewed_confirmed'),
            'auto_send_enabled': self._auto_send_enabled,
            'checked_at': int(self._wall()),
            'broken_targets': broken_names[:12],
            'message': summary[:360],
        }


def load_multi_streak_config(path: Path, state_file: Path) -> tuple[list[StreakTargetConfig], bool, str]:
    """Load allowlisted multi-target config from a private JSON file."""
    raw = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise ValueError('Targets file must be a JSON object')
    owner_uid = str(raw.get('owner_uid') or '').strip()
    owner_sec_uid = str(raw.get('owner_sec_uid') or '').strip()
    auto_send = bool(raw.get('auto_send_enabled', False))
    not_before = str(raw.get('not_before_date') or '').strip()
    entries = raw.get('targets')
    if not owner_uid or not isinstance(entries, list) or not entries:
        raise ValueError('Targets file requires owner_uid and non-empty targets list')
    configs: list[StreakTargetConfig] = []
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError('Each target entry must be a JSON object')
        cfg = StreakTargetConfig(
            conv_id=str(item.get('conv_id') or '').strip(),
            owner_uid=owner_uid,
            owner_sec_uid=owner_sec_uid,
            peer_sec_uid=str(item.get('peer_sec_uid') or '').strip(),
            display_title=str(item.get('display_title') or '').strip(),
            state_file=state_file,
            auto_send_enabled=auto_send,
            not_before_date=not_before,
        )
        cfg.validate()
        configs.append(cfg)
    return configs, auto_send, not_before
