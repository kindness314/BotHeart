"""GitHub issue / PR 轮询提醒。

配置（.env）::

    BOTHEART_GITHUB_REPOS=owner/repo1,owner/repo2
    BOTHEART_GITHUB_TOKEN=ghp_xxx            # 可选
    BOTHEART_GITHUB_POLL_MIN=5               # 分钟
    BOTHEART_GITHUB_NOTIFY_CHANNEL=qq:group:123456   # 也支持 qqbot: / weixin: 前缀
    BOTHEART_GITHUB_NOTIFY_EXISTING=false    # 首次是否补发已有条目

首次运行只建立基线，不补发历史；之后出现的新 issue / PR 会去重后提醒。
提醒发送成功才写入去重表；未配置通道或发送失败时保留游标，下一轮重试。
`/github` 查看状态，`/github check` 立即检查（主人）。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from datetime import datetime
from typing import Any

import aiohttp

from botheart.config import settings
from botheart.logging import get_logger
from botheart.guardrails import GuardrailBlocked
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatChannel, Platform

log = get_logger(__name__)

plugin = BotPlugin(
    name="github_watch",
    description="GitHub issue / PR 轮询提醒",
    version="1.0",
    author="BotHeart",
)

_REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
# 可作为通知目标的平台前缀（通道 key 的第一段）
_NOTIFY_PLATFORMS = (Platform.QQ.value, Platform.QQBOT.value, Platform.WEIXIN.value)
_SEEN_SCHEMA = """
CREATE TABLE IF NOT EXISTS github_seen (
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  kind TEXT NOT NULL DEFAULT 'issue',
  title TEXT DEFAULT '',
  url TEXT DEFAULT '',
  author TEXT DEFAULT '',
  created_at TEXT DEFAULT '',
  notified_at REAL DEFAULT 0,
  PRIMARY KEY(repo, number)
);
CREATE INDEX IF NOT EXISTS idx_github_seen_repo ON github_seen(repo, number);
"""

_task: asyncio.Task | None = None


def _repos() -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for part in (settings.github_repos or "").replace("，", ",").split(","):
        repo = part.strip().strip("/")
        if not repo:
            continue
        if not _REPO_RE.match(repo):
            log.warning("忽略非法 GitHub 仓库配置: %s（应为 owner/repo）", repo)
            continue
        if repo not in seen:
            seen.add(repo)
            result.append(repo)
    return result


def _parse_channel(value: str) -> ChatChannel | None:
    # maxsplit=2：微信等平台的会话 id 自身可能含冒号
    parts = (value or "").strip().split(":", 2)
    if len(parts) == 3 and parts[0] in _NOTIFY_PLATFORMS and parts[1] in ("private", "group") and parts[2]:
        return ChatChannel(platform=Platform(parts[0]), channel_type=parts[1], channel_id=parts[2])
    return None


def _target_channel() -> ChatChannel | None:
    channel = _parse_channel(settings.github_notify_channel)
    if channel:
        return channel
    for platform, external_id in settings.owner_bindings():
        if platform in _NOTIFY_PLATFORMS:
            return ChatChannel(platform=Platform(platform), channel_type="private", channel_id=external_id)
    return None


def _fmt_created(value: str) -> str:
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


def _notice_text(repo: str, item: dict[str, Any], kind: str) -> str:
    label = "PR" if kind == "pr" else "Issue"
    number = item.get("number")
    title = (item.get("title") or "").strip() or "（无标题）"
    user = (item.get("user") or {}).get("login") or "unknown"
    url = item.get("html_url") or f"https://github.com/{repo}/issues/{number}"
    created = _fmt_created(str(item.get("created_at") or ""))
    lines = [
        f"🆕 {repo} 新 {label} #{number}",
        title,
        f"作者：{user}" + (f" ｜ {created}" if created else ""),
        url,
    ]
    return "\n".join(lines)


def _headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "BotHeart-GitHubWatch",
    }
    if settings.github_token:
        headers["Authorization"] = f"Bearer {settings.github_token}"
    return headers


async def _existing_numbers(ctx: PluginContext, repo: str, numbers: list[int]) -> set[int]:
    if not numbers:
        return set()
    placeholders = ",".join("?" for _ in numbers)
    rows = await ctx.db.query(
        f"SELECT number FROM github_seen WHERE repo=? AND number IN ({placeholders})",
        (repo, *numbers),
    )
    return {int(r["number"]) for r in rows}


async def _insert_seen(ctx: PluginContext, repo: str, item: dict[str, Any], kind: str, notified: bool) -> None:
    await ctx.db.execute(
        "INSERT OR IGNORE INTO github_seen(repo, number, kind, title, url, author, created_at, notified_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            repo,
            int(item.get("number") or 0),
            kind,
            str(item.get("title") or ""),
            str(item.get("html_url") or ""),
            str((item.get("user") or {}).get("login") or ""),
            str(item.get("created_at") or ""),
            time.time() if notified else 0,
        ),
    )


async def _notify_and_record(
    ctx: PluginContext, repo: str, items: list[tuple[dict[str, Any], str]]
) -> int:
    """发送提醒，只有发送成功才写入去重表；失败或未配置通道时下轮继续重试。"""
    channel = _target_channel()
    if channel is None:
        log.warning("GitHub 有新条目但未配置通知通道（github_notify_channel / owner_binding）")
        return 0
    sent = 0
    for item, kind in items:
        try:
            await ctx.send_text(channel, _notice_text(repo, item, kind))
        except GuardrailBlocked:
            raise
        except Exception:
            log.exception("GitHub 提醒发送失败: %s#%s", repo, item.get("number"))
            continue
        await _insert_seen(ctx, repo, item, kind, notified=True)
        sent += 1
    return sent


async def _record_check(ctx: PluginContext, repo: str, state: str, *, found=(), error: str = '') -> None:
    result = {'state': state, 'checked_at': time.time(), 'new_count': len(found),
              'items': [{'number': item['number'], 'kind': kind, 'title': str(item.get('title') or '')[:160]}
                        for item, kind in found[:10]]}
    if error:
        result['error'] = error
    await ctx.db.kv_set(f'github:last_result:{repo}', json.dumps(result, ensure_ascii=False))


async def _poll_repo(ctx: PluginContext, session: aiohttp.ClientSession, repo: str) -> list[tuple[dict, str]]:
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = _headers()
    etag = await ctx.db.kv_get(f"github:etag:{repo}")
    if etag:
        headers["If-None-Match"] = etag
    params = {"state": "all", "sort": "created", "direction": "desc", "per_page": "50"}
    new_etag = None
    try:
        async with ctx.guardrails.request("https://api.github.com", operation="github", billable=False):
            async with session.get(url, headers=headers, params=params) as resp:
                if resp.status == 304:
                    await ctx.db.kv_set(f"github:last_check:{repo}", str(time.time()))
                    await ctx.db.kv_set(f"github:last_error:{repo}", "")
                    await _record_check(ctx, repo, 'unchanged')
                    return []
                if resp.status == 403:
                    body = (await resp.text())[:300]
                    log.warning("GitHub API 限流/拒绝 %s: %s", repo, body)
                    await ctx.db.kv_set(f"github:last_error:{repo}", f"HTTP 403: {body}")
                    await _record_check(ctx, repo, 'failed', error='HTTP 403')
                    return []
                resp.raise_for_status()
                payload = await resp.json()
                new_etag = resp.headers.get("ETag")
    except GuardrailBlocked:
        raise
    except (aiohttp.ClientError, ValueError) as exc:
        log.warning("GitHub 请求失败 %s: %s", repo, exc)
        await ctx.db.kv_set(f"github:last_error:{repo}", f"请求失败: {exc}")
        code = getattr(exc, 'status', None)
        await _record_check(ctx, repo, 'failed', error=f'HTTP {code}' if code else type(exc).__name__)
        return []
    except asyncio.TimeoutError:
        log.warning("GitHub 请求超时 %s", repo)
        await ctx.db.kv_set(f"github:last_error:{repo}", "请求超时")
        await _record_check(ctx, repo, 'failed', error='请求超时')
        return []

    if not isinstance(payload, list):
        await ctx.db.kv_set(f"github:last_error:{repo}", "GitHub 返回格式异常")
        await _record_check(ctx, repo, 'failed', error='GitHub 返回格式异常')
        return []

    items: list[tuple[dict, str]] = []
    for item in payload:
        if not isinstance(item, dict) or not item.get("number"):
            continue
        kind = "pr" if item.get("pull_request") else "issue"
        items.append((item, kind))

    baseline_key = f"github:baseline:{repo}"
    baseline = await ctx.db.kv_get(baseline_key)
    numbers = [int(item["number"]) for item, _ in items]
    seen = await _existing_numbers(ctx, repo, numbers)

    if baseline is None:
        notify_existing = settings.github_notify_existing
        to_notify = (
            [(item, kind) for item, kind in items if int(item["number"]) not in seen][:10]
            if notify_existing
            else []
        )
        notify_numbers = {int(item["number"]) for item, _ in to_notify}
        # 不补发的历史条目直接标记已通知；要补发的等发送成功后再落库。
        for item, kind in items:
            if int(item["number"]) in notify_numbers:
                continue
            await _insert_seen(ctx, repo, item, kind, notified=True)
        await ctx.db.kv_set(baseline_key, str(time.time()))
        delivered = 0
        if notify_existing and to_notify:
            delivered = await _notify_and_record(ctx, repo, to_notify)
        # 有未送达的条目时保留旧 ETag，下一轮重新拉取完整列表重试。
        if new_etag and delivered == len(to_notify):
            await ctx.db.kv_set(f"github:etag:{repo}", new_etag)
        log.info("GitHub 监控建立基线 %s：%d 条（补发=%s）", repo, len(items), notify_existing)
        await ctx.db.kv_set(f"github:last_check:{repo}", str(time.time()))
        await ctx.db.kv_set(f"github:last_error:{repo}", "")
        await _record_check(ctx, repo, 'baseline', found=to_notify)
        return to_notify if notify_existing else []

    fresh = [(item, kind) for item, kind in items if int(item["number"]) not in seen]
    # 按创建时间从旧到新提醒，避免刷屏顺序颠倒
    fresh.sort(key=lambda pair: str(pair[0].get("created_at") or ""))
    delivered = await _notify_and_record(ctx, repo, fresh) if fresh else 0
    if new_etag and delivered == len(fresh):
        await ctx.db.kv_set(f"github:etag:{repo}", new_etag)

    await ctx.db.kv_set(f"github:last_check:{repo}", str(time.time()))
    await ctx.db.kv_set(f"github:last_error:{repo}", "")
    await _record_check(ctx, repo, 'updated' if fresh else 'unchanged', found=fresh)
    return fresh


_poll_lock = asyncio.Lock()


async def _poll_once(ctx: PluginContext) -> list[tuple[str, dict, str]]:
    repos = _repos()
    if not repos:
        return []
    async with _poll_lock:
        timeout = aiohttp.ClientTimeout(total=30)
        results: list[tuple[str, dict, str]] = []
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for repo in repos:
                try:
                    fresh = await _poll_repo(ctx, session, repo)
                except GuardrailBlocked:
                    await _record_check(ctx, repo, 'failed', error='请求被运行策略阻止')
                    raise
                results.extend((repo, item, kind) for item, kind in fresh)
        return results


async def _loop(ctx: PluginContext) -> None:
    while True:
        try:
            await _poll_once(ctx)
        except asyncio.CancelledError:
            raise
        except GuardrailBlocked as exc:
            log.info("GitHub 轮询已暂停：%s", exc)
        except Exception:
            log.exception("GitHub 轮询异常")
        await asyncio.sleep(max(60, int(settings.github_poll_min) * 60))


async def _status_lines(ctx: PluginContext) -> list[str]:
    repos = _repos()
    if not repos:
        return ["GitHub 监控未配置：请在 .env 设置 BOTHEART_GITHUB_REPOS=owner/repo"]
    target = _target_channel()
    lines = [
        f"GitHub 监控：{', '.join(repos)}",
        f"轮询间隔：{settings.github_poll_min} 分钟 ｜ 通知：{target.key() if target else '未配置'}",
    ]
    for repo in repos:
        last = await ctx.db.kv_get(f"github:last_check:{repo}")
        err = await ctx.db.kv_get(f"github:last_error:{repo}")
        when = datetime.fromtimestamp(float(last)).strftime("%Y-%m-%d %H:%M") if last else "尚未检查"
        line = f"- {repo}：上次检查 {when}"
        if err:
            line += f"（错误：{err}）"
        lines.append(line)
    return lines


@plugin.tool(
    'github_monitor_status',
    description=('只读查询 BotHeart 配置的 GitHub 仓库监控，以及最近一次检查的状态和发现。'
                 '用于「还在监控吗」「上一次检查到了什么」。无需实时检查，不改订阅，不发通知，仅拥有者可用。'),
    parameters={'type': 'object', 'properties': {
        'repo': {'type': 'string', 'description': '可选 owner/repo；省略查看全部配置'},
    }, 'additionalProperties': False},
)
async def monitor_status(ctx: PluginContext, repo: str = '') -> str:
    if ctx.msg is None or not await ctx.is_owner(ctx.msg):
        return json.dumps({'error': '仅拥有者可查看监控状态。'}, ensure_ascii=False)
    configured = _repos()
    requested = repo.strip().casefold()
    selected = [item for item in configured if not requested or item.casefold() == requested]
    rows = []
    for item in selected:
        raw = await ctx.db.kv_get(f'github:last_result:{item}')
        if raw:
            result = json.loads(raw)
        else:
            last = await ctx.db.kv_get(f'github:last_check:{item}')
            error = await ctx.db.kv_get(f'github:last_error:{item}')
            result = {'state': 'legacy_error' if error else 'legacy_check' if last else 'never_checked',
                      'checked_at': float(last) if last and not error else None}
        rows.append({'repo': item, **result})
    return json.dumps({'configured': bool(configured), 'monitored': bool(selected),
                       'poll_minutes': settings.github_poll_min, 'notifications_configured': _target_channel() is not None,
                       'repositories': rows}, ensure_ascii=False)


@plugin.command("github", aliases=("gh",), description="GitHub 监控状态 / 立即检查", permission="owner")
async def cmd_github(ctx: PluginContext, msg, args: str):
    text = (args or "").strip().lower()
    if text in ("check", "检查", "now"):
        if not await ctx.is_owner(msg):
            return "只有主人能立即触发检查"
        fresh = await _poll_once(ctx)
        if not fresh:
            return "检查完成，没有新的 issue / PR"
        return f"检查完成，发现 {len(fresh)} 条新内容：\n" + "\n".join(
            f"{repo}#{item.get('number')} {item.get('title') or ''}" for repo, item, _ in fresh[:10]
        )
    return "\n".join(await _status_lines(ctx))


@plugin.setup
async def setup(ctx: PluginContext) -> None:
    global _task
    await ctx.db.conn.executescript(_SEEN_SCHEMA)
    await ctx.db.conn.commit()
    if _task and not _task.done():
        _task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _task
        _task = None
    if not _repos():
        log.warning("GitHub 监控已启用但未配置 BOTHEART_GITHUB_REPOS，跳过轮询")
        return
    _task = asyncio.create_task(_loop(ctx), name="github-watch")
    log.info("GitHub 监控启动：%s（每 %s 分钟）", ", ".join(_repos()), settings.github_poll_min)


@plugin.teardown
async def teardown(ctx: PluginContext) -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await _task
    _task = None
