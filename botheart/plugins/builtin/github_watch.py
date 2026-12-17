"""GitHub 全仓库定时监控（PR / Issue / PR 状态变动）+ 基于个人仓库画像的优秀项目推荐雷达。

配置（.env / compose）::

    BOTHEART_GITHUB_OWNER_USERNAME=kindness314       # 自动定时同步该账号下全部公开仓库
    BOTHEART_GITHUB_REPOS=owner/repo1,owner/repo2    # 可选，额外手动指定的仓库
    BOTHEART_GITHUB_TOKEN=github_pat_xxx             # 可选，或用 BOTHEART_GITHUB_TOKEN_FILE 指向 0600 密钥文件
    BOTHEART_GITHUB_TOKEN_FILE=/run/secrets/github_token
    BOTHEART_GITHUB_REPO_SYNC_HOURS=6                # 定时刷新仓库列表与兴趣画像间隔
    BOTHEART_GITHUB_POLL_MIN=10                      # PR/Issue 轮询间隔（分钟）
    BOTHEART_GITHUB_NOTIFY_CHANNEL=qqbot:private:xxx # 通知目标（留空默认主人私聊）
    BOTHEART_GITHUB_NOTIFY_EXISTING=false            # 首次建基线是否补发历史条目
    BOTHEART_GITHUB_DISCOVER_ENABLED=true            # 是否每日推荐 1 个优秀开源项目
    BOTHEART_GITHUB_DISCOVER_INTERVAL_HOURS=24
    BOTHEART_GITHUB_DISCOVER_HOUR=10

首次运行只建立基线，不补发历史；之后出现的新 Issue / PR、以及已跟踪 PR 的合并/关闭/新评论都会去重后提醒。
`/github` 查看状态，`/github check` 立即检查，`/github sync` 立即同步全部仓库，`/github recommend [方向]` 立即推荐项目。
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiohttp

from botheart.config import settings
from botheart.core import clock
from botheart.core.outbound_history import record_safe_plugin_event
from botheart.guardrails import GuardrailBlocked
from botheart.logging import get_logger
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChannelType, ChatChannel, Platform
from botheart.tasks import OPEN_STATUSES, TaskStore

log = get_logger(__name__)

plugin = BotPlugin(
    name="github_watch",
    description="GitHub 全仓库 PR/Issue 监控与基于个人仓库画像的优秀项目推荐",
    version="2.0",
    author="BotHeart",
)

_API = "https://api.github.com"
_MAX_GH_RESPONSE_BYTES = 4 * 1024 * 1024
_REPO_RE = re.compile(r"^(?!\.{1,2}/)[A-Za-z0-9_.-]+/(?!\.{1,2}$)[A-Za-z0-9_.-]+$")
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_NOTIFY_PLATFORMS = (Platform.QQ.value, Platform.QQBOT.value, Platform.WEIXIN.value)
_MAX_MONITORED_REPOS = 50


def _gh_session(timeout_s: float) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=timeout_s),
        trust_env=False,
        cookie_jar=aiohttp.DummyCookieJar(),
    )


async def _read_bounded_json(resp: Any) -> Any:
    content = getattr(resp, "content", None)
    if content is not None and hasattr(content, "iter_chunked"):
        chunks: list[bytes] = []
        total = 0
        async for chunk in content.iter_chunked(65536):
            total += len(chunk)
            if total > _MAX_GH_RESPONSE_BYTES:
                raise ValueError("GitHub 响应体积超出上限")
            chunks.append(chunk)
        return json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
    return await resp.json()

_SCHEMA = """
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

CREATE TABLE IF NOT EXISTS github_pr_state (
  repo TEXT NOT NULL,
  number INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'open',
  merged INTEGER NOT NULL DEFAULT 0,
  comments_count INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT DEFAULT '',
  title TEXT DEFAULT '',
  url TEXT DEFAULT '',
  PRIMARY KEY(repo, number)
);

CREATE TABLE IF NOT EXISTS github_recommended_seen (
  full_name TEXT PRIMARY KEY,
  stars INTEGER NOT NULL DEFAULT 0,
  language TEXT DEFAULT '',
  reason TEXT DEFAULT '',
  recommended_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS github_ci_seen (
  repo TEXT NOT NULL,
  run_id INTEGER NOT NULL,
  workflow TEXT DEFAULT '',
  branch TEXT DEFAULT '',
  conclusion TEXT DEFAULT '',
  html_url TEXT DEFAULT '',
  notified_at REAL DEFAULT 0,
  PRIMARY KEY(repo, run_id)
);

CREATE TABLE IF NOT EXISTS github_release_seen (
  repo TEXT NOT NULL,
  tag TEXT NOT NULL,
  name TEXT DEFAULT '',
  html_url TEXT DEFAULT '',
  published_at TEXT DEFAULT '',
  notified_at REAL DEFAULT 0,
  PRIMARY KEY(repo, tag)
);
"""

_DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
    "ai-agent": ("agent", "llm", "bot", "mcp", "rag", "openai", "deepseek", "assistant", "智能体", "对话"),
    "android": ("android", "kotlin", "compose", "apk", "gradle", "mobile", "安卓"),
    "python": ("python", "fastapi", "asyncio", "sqlite", "pytest", "pydantic"),
    "automation": ("automation", "playwright", "chrome", "relay", "crawler", "bot", "自动化", "签到"),
    "web-ui": ("frontend", "canvas", "css", "dashboard", "svelte", "react", "vue", "panel", "面板"),
    "cli-devtools": ("cli", "terminal", "shell", "docker", "sandbox", "devtools", "工具"),
}

_task: asyncio.Task | None = None
_poll_lock = asyncio.Lock()


def _github_token() -> str:
    tok = (settings.github_token or "").strip()
    if tok:
        return tok
    path_str = (settings.github_token_file or "").strip()
    if path_str:
        try:
            p = Path(path_str)
            if p.is_file():
                return p.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return ""


def _headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "BotHeart-GitHubWatch",
    }
    tok = _github_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    return headers


def _explicit_repos() -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for part in (settings.github_repos or "").replace("，", ",").split(","):
        repo = part.strip().strip("/")
        if not repo:
            continue
        if not _REPO_RE.match(repo):
            log.warning("忽略非法 GitHub 仓库配置: %s（应为 owner/repo）", repo)
            continue
        key = repo.casefold()
        if key not in seen:
            seen.add(key)
            result.append(repo)
    return result


# 保持向后兼容（现有单测或外部引用 _repos）
def _repos() -> list[str]:
    return _explicit_repos()


def _owner_username() -> str:
    raw = (settings.github_owner_username or "").strip()
    return raw if raw and _OWNER_RE.match(raw) else ""


def _has_monitor_source() -> bool:
    return bool(_explicit_repos() or _owner_username() or _github_token())


async def _cached_synced_repos(ctx: PluginContext) -> list[dict[str, Any]]:
    raw = await ctx.db.kv_get("github:synced_repos")
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return [item for item in data if isinstance(item, dict) and item.get("full_name")]
    except ValueError:
        return []


async def _active_repos(ctx: PluginContext) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for repo in _explicit_repos():
        k = repo.casefold()
        if k not in seen:
            seen.add(k)
            merged.append(repo)
    for item in await _cached_synced_repos(ctx):
        repo = str(item.get("full_name") or "").strip()
        if not repo or not _REPO_RE.match(repo):
            continue
        k = repo.casefold()
        if k not in seen:
            seen.add(k)
            merged.append(repo)
        if len(merged) >= _MAX_MONITORED_REPOS:
            break
    return merged


def _extract_interest_profile(repo_items: list[dict[str, Any]]) -> dict[str, Any]:
    """从主人的全部仓库中自动提炼技术栈、主题与关键词画像（非 fork 仓库权重更高）。"""
    lang_counts: Counter[str] = Counter()
    topic_counts: Counter[str] = Counter()
    domain_counts: Counter[str] = Counter()

    for item in repo_items:
        weight = 1 if item.get("fork") else 3
        lang = str(item.get("language") or "").strip()
        if lang:
            lang_counts[lang] += weight
        for topic in item.get("topics") or ():
            t = str(topic).strip().lower()
            if t:
                topic_counts[t] += weight
        blob = " ".join([
            str(item.get("full_name") or ""),
            str(item.get("description") or ""),
            " ".join(str(x) for x in (item.get("topics") or ())),
        ]).lower()
        for domain, kws in _DOMAIN_KEYWORDS.items():
            if any(kw in blob for kw in kws):
                domain_counts[domain] += weight

    extra_topics = [
        t.strip().lower()
        for t in (settings.github_discover_topics or "").replace("，", ",").split(",")
        if t.strip()
    ]
    for t in extra_topics:
        topic_counts[t] += 5

    languages = [k for k, _ in lang_counts.most_common(5)]
    topics = [k for k, _ in topic_counts.most_common(8)]
    domains = [k for k, _ in domain_counts.most_common(5)]
    return {
        "languages": languages,
        "topics": topics,
        "domains": domains,
        "repo_count": len(repo_items),
        "updated_at": time.time(),
    }


async def _fetch_paginated_repos(
    ctx: PluginContext, session: aiohttp.ClientSession, url: str, params: dict[str, str]
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    for page in range(1, 4):
        page_params = {**params, "per_page": "100", "page": str(page)}
        try:
            async with ctx.guardrails.request(_API, operation="github", billable=False):
                async with session.get(url, headers=_headers(), params=page_params, allow_redirects=False) as resp:
                    if resp.status in (301, 302, 307, 308, 401, 403, 404):
                        log.warning("同步 GitHub 仓库列表失败 %s: HTTP %s", url, resp.status)
                        break
                    resp.raise_for_status()
                    batch = await _read_bounded_json(resp)
        except GuardrailBlocked:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.warning("同步 GitHub 仓库列表异常 %s: %s", url, exc)
            break
        if not isinstance(batch, list) or not batch:
            break
        collected.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < 100:
            break
    return collected


async def _sync_owner_repos(
    ctx: PluginContext, session: aiohttp.ClientSession, *, force: bool = False
) -> list[dict[str, Any]]:
    """定时拉取主人全部公开仓库 + Token 可见的授权/私有仓库，并更新兴趣画像。"""
    owner = _owner_username()
    has_token = bool(_github_token())
    if not owner and not has_token:
        return await _cached_synced_repos(ctx)

    now = time.time()
    if not force:
        last_raw = await ctx.db.kv_get("github:synced_repos_at")
        if last_raw:
            try:
                if now - float(last_raw) < max(1, int(settings.github_repo_sync_hours)) * 3600:
                    return await _cached_synced_repos(ctx)
            except ValueError:
                pass

    raw_items: list[dict[str, Any]] = []
    if owner:
        raw_items.extend(
            await _fetch_paginated_repos(
                ctx, session, f"{_API}/users/{owner}/repos", {"type": "owner", "sort": "pushed"}
            )
        )
    if has_token:
        raw_items.extend(
            await _fetch_paginated_repos(
                ctx,
                session,
                f"{_API}/user/repos",
                {"affiliation": "owner,collaborator,organization_member", "sort": "pushed"},
            )
        )

    if not raw_items:
        return await _cached_synced_repos(ctx)

    dedup: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        full_name = str(item.get("full_name") or "").strip()
        if not full_name or not _REPO_RE.match(full_name):
            continue
        if item.get("archived") or item.get("disabled"):
            continue
        # 若指定了 github_owner_username，优先收敛为本人仓库或明确作为协作者的仓库（避免误扫无关组织大库）
        if owner:
            repo_owner = full_name.split("/", 1)[0].casefold()
            if repo_owner != owner.casefold() and not item.get("private"):
                # 公开库只自动纳入主人名下；私有库（如特意邀请 HeartDream314 的协作者私库）同样纳入
                continue
        key = full_name.casefold()
        dedup[key] = {
            "full_name": full_name,
            "language": str(item.get("language") or ""),
            "topics": [str(t) for t in (item.get("topics") or ())[:10]],
            "description": str(item.get("description") or "")[:240],
            "pushed_at": str(item.get("pushed_at") or ""),
            "private": bool(item.get("private")),
            "fork": bool(item.get("fork")),
            "stars": int(item.get("stargazers_count") or 0),
        }

    synced = sorted(dedup.values(), key=lambda x: x.get("pushed_at") or "", reverse=True)[:_MAX_MONITORED_REPOS]
    profile = _extract_interest_profile(synced)
    await ctx.db.kv_set("github:synced_repos", json.dumps(synced, ensure_ascii=False))
    await ctx.db.kv_set("github:synced_repos_at", str(now))
    await ctx.db.kv_set("github:interest_profile", json.dumps(profile, ensure_ascii=False))
    log.info(
        "GitHub 全仓库同步完成：共 %d 个活跃仓库（主语言=%s，方向=%s）",
        len(synced),
        ",".join(profile["languages"][:3]) or "未知",
        ",".join(profile["domains"][:3]) or "通用",
    )
    return synced


def _parse_channel(value: str) -> ChatChannel | None:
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
        return dt.astimezone().strftime("%m-%d %H:%M")
    except ValueError:
        return value


def _notice_text(repo: str, item: dict[str, Any], kind: str) -> str:
    label = "PR" if kind == "pr" else "Issue"
    number = item.get("number")
    title = (item.get("title") or "").strip() or "（无标题）"
    user = (item.get("user") or {}).get("login") or "unknown"
    url = item.get("html_url") or f"https://github.com/{repo}/issues/{number}"
    created = _fmt_created(str(item.get("created_at") or ""))
    when = f" · {created}" if created else ""
    return f"{repo} 有新 {label} #{number}（{user}{when}）：{title}\n{url}"


def _pr_update_text(repo: str, item: dict[str, Any], change_label: str) -> str:
    number = item.get("number")
    title = (item.get("title") or "").strip() or "（无标题）"
    url = item.get("html_url") or f"https://github.com/{repo}/pull/{number}"
    return f"{repo} 的 PR #{number} {change_label}：{title}\n{url}"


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


def _pr_snapshot_fields(item: dict[str, Any]) -> tuple[str, int, int, str]:
    state = str(item.get("state") or "open").lower()
    pr_meta = item.get("pull_request") if isinstance(item.get("pull_request"), dict) else {}
    merged = 1 if pr_meta.get("merged_at") else 0
    comments = int(item.get("comments") or 0)
    updated_at = str(item.get("updated_at") or "")
    return state, merged, comments, updated_at


async def _upsert_pr_state(ctx: PluginContext, repo: str, item: dict[str, Any]) -> None:
    number = int(item.get("number") or 0)
    if number <= 0:
        return
    state, merged, comments, updated_at = _pr_snapshot_fields(item)
    await ctx.db.execute(
        "INSERT INTO github_pr_state(repo, number, state, merged, comments_count, updated_at, title, url) "
        "VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(repo, number) DO UPDATE SET "
        "state=excluded.state, merged=excluded.merged, comments_count=excluded.comments_count, "
        "updated_at=excluded.updated_at, title=excluded.title, url=excluded.url",
        (
            repo,
            number,
            state,
            merged,
            comments,
            updated_at,
            str(item.get("title") or ""),
            str(item.get("html_url") or ""),
        ),
    )


async def _detect_pr_updates(
    ctx: PluginContext, repo: str, pr_items: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], str]]:
    """对比已跟踪 PR 的状态变化（合并/关闭/重开/新增评论）。"""
    if not pr_items:
        return []
    nums = [int(it["number"]) for it in pr_items if it.get("number")]
    if not nums:
        return []
    placeholders = ",".join("?" for _ in nums)
    rows = await ctx.db.query(
        f"SELECT number, state, merged, comments_count FROM github_pr_state WHERE repo=? AND number IN ({placeholders})",
        (repo, *nums),
    )
    prev_map = {int(r["number"]): r for r in rows}
    updates: list[tuple[dict[str, Any], str]] = []
    for item in pr_items:
        num = int(item.get("number") or 0)
        prev = prev_map.get(num)
        if prev is None:
            await _upsert_pr_state(ctx, repo, item)
            continue
        state, merged, comments, _ = _pr_snapshot_fields(item)
        prev_state = str(prev["state"] or "open")
        prev_merged = int(prev["merged"] or 0)
        prev_comments = int(prev["comments_count"] or 0)

        label = ""
        if merged and not prev_merged:
            label = "已合并"
        elif state == "closed" and prev_state != "closed":
            label = "已关闭"
        elif state == "open" and prev_state == "closed":
            label = "已重新打开"
        elif comments > prev_comments:
            delta = comments - prev_comments
            label = f"有 {delta} 条新评论"

        if label:
            updates.append((item, label))
        else:
            await _upsert_pr_state(ctx, repo, item)
    return updates


async def _bg_channel_enabled(ctx: PluginContext, channel: ChatChannel) -> bool:
    """后台主动推送前 fail-closed 复核通道私聊约束、拥有者归属与全局开关（R9-09）。"""
    if channel.channel_type != ChannelType.PRIVATE:
        return False
    db = getattr(ctx, "db", None)
    if db is None:
        return False
    if channel.platform.value != "console":
        binding = await db.query_one(
            "SELECT is_owner FROM bindings WHERE platform=? AND external_id=? LIMIT 1",
            (channel.platform.value, channel.channel_id),
        )
        is_bound_owner = binding is not None and bool(binding.get("is_owner"))
        if not (is_bound_owner or settings.matches_owner(channel.platform.value, channel.channel_id)):
            return False
    val = await db.kv_get(channel.key())
    # 显式关闭（非空且非 "0"）时拒绝后台推送；未登记过开关的测试/旧环境兼容放行
    if val is not None and val != "0":
        return False
    perm = getattr(ctx, "send_permission", None)
    if callable(perm):
        try:
            allowed = perm(channel)
            if inspect.isawaitable(allowed):
                allowed = await allowed
            if not allowed:
                return False
        except Exception:
            return False
    return True


async def _is_owner_private_msg(ctx: PluginContext, msg: Any) -> bool:
    if (
        msg is None
        or getattr(msg, "is_self", False)
        or getattr(msg, "trigger", "message") != "message"
        or msg.channel.channel_type != ChannelType.PRIVATE
        or msg.platform != msg.channel.platform
        or (msg.platform.value != "console" and msg.sender_id != msg.channel.channel_id)
    ):
        return False
    return bool(await ctx.is_owner(msg))


async def _notify_and_record(
    ctx: PluginContext, repo: str, items: list[tuple[dict[str, Any], str]]
) -> int:
    channel = _target_channel()
    if channel is None:
        log.warning("GitHub 有新条目但未配置通知通道（github_notify_channel / owner_binding）")
        return 0
    if not await _bg_channel_enabled(ctx, channel):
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
        if kind == "pr":
            await _upsert_pr_state(ctx, repo, item)
        sent += 1
    return sent


async def _notify_pr_updates(
    ctx: PluginContext, repo: str, updates: list[tuple[dict[str, Any], str]]
) -> int:
    channel = _target_channel()
    if channel is None:
        return 0
    if not await _bg_channel_enabled(ctx, channel):
        return 0
    sent = 0
    for item, change_label in updates:
        try:
            await ctx.send_text(channel, _pr_update_text(repo, item, change_label))
        except GuardrailBlocked:
            raise
        except Exception:
            log.exception("GitHub PR 变动提醒发送失败: %s#%s", repo, item.get("number"))
            continue
        await _upsert_pr_state(ctx, repo, item)
        sent += 1
    return sent


async def _record_check(ctx: PluginContext, repo: str, state: str, *, found=(), error: str = "") -> None:
    result = {
        "state": state,
        "checked_at": time.time(),
        "new_count": len(found),
        "items": [
            {"number": item["number"], "kind": kind, "title": str(item.get("title") or "")[:160]}
            for item, kind in found[:10]
        ],
    }
    if error:
        result["error"] = error
    await ctx.db.kv_set(f"github:last_result:{repo}", json.dumps(result, ensure_ascii=False))


async def _poll_repo(ctx: PluginContext, session: aiohttp.ClientSession, repo: str) -> list[tuple[dict, str]]:
    url = f"{_API}/repos/{repo}/issues"
    headers = _headers()
    etag = await ctx.db.kv_get(f"github:etag:{repo}")
    if etag:
        headers["If-None-Match"] = etag
    params = {"state": "all", "sort": "updated", "direction": "desc", "per_page": "30"}
    new_etag = None
    try:
        async with ctx.guardrails.request(_API, operation="github", billable=False):
            async with session.get(url, headers=headers, params=params, allow_redirects=False) as resp:
                if resp.status == 304:
                    await ctx.db.kv_set(f"github:last_check:{repo}", str(time.time()))
                    await ctx.db.kv_set(f"github:last_error:{repo}", "")
                    await _record_check(ctx, repo, "unchanged")
                    return []
                if resp.status in (301, 302, 307, 308, 403, 404):
                    body = (await resp.content.read(300)).decode("utf-8", errors="replace")
                    log.warning("GitHub API %s %s: %s", resp.status, repo, body)
                    await ctx.db.kv_set(f"github:last_error:{repo}", f"HTTP {resp.status}: {body}")
                    await _record_check(ctx, repo, "failed", error=f"HTTP {resp.status}")
                    return []
                resp.raise_for_status()
                payload = await _read_bounded_json(resp)
                new_etag = resp.headers.get("ETag")
    except GuardrailBlocked:
        raise
    except (aiohttp.ClientError, ValueError) as exc:
        log.warning("GitHub 请求失败 %s: %s", repo, exc)
        await ctx.db.kv_set(f"github:last_error:{repo}", f"请求失败: {exc}")
        code = getattr(exc, "status", None)
        await _record_check(ctx, repo, "failed", error=f"HTTP {code}" if code else type(exc).__name__)
        return []
    except asyncio.TimeoutError:
        log.warning("GitHub 请求超时 %s", repo)
        await ctx.db.kv_set(f"github:last_error:{repo}", "请求超时")
        await _record_check(ctx, repo, "failed", error="请求超时")
        return []

    if not isinstance(payload, list):
        await ctx.db.kv_set(f"github:last_error:{repo}", "GitHub 返回格式异常")
        await _record_check(ctx, repo, "failed", error="GitHub 返回格式异常")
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
        for item, kind in items:
            if int(item["number"]) in notify_numbers:
                continue
            await _insert_seen(ctx, repo, item, kind, notified=True)
            if kind == "pr":
                await _upsert_pr_state(ctx, repo, item)
        await ctx.db.kv_set(baseline_key, str(time.time()))
        delivered = 0
        if notify_existing and to_notify:
            delivered = await _notify_and_record(ctx, repo, to_notify)
        if new_etag and delivered == len(to_notify):
            await ctx.db.kv_set(f"github:etag:{repo}", new_etag)
        log.info("GitHub 监控建立基线 %s：%d 条（补发=%s）", repo, len(items), notify_existing)
        await ctx.db.kv_set(f"github:last_check:{repo}", str(time.time()))
        await ctx.db.kv_set(f"github:last_error:{repo}", "")
        await _record_check(ctx, repo, "baseline", found=to_notify)
        return to_notify if notify_existing else []

    fresh = [(item, kind) for item, kind in items if int(item["number"]) not in seen]
    fresh.sort(key=lambda pair: str(pair[0].get("created_at") or ""))
    delivered = await _notify_and_record(ctx, repo, fresh) if fresh else 0

    existing_prs = [item for item, kind in items if kind == "pr" and int(item["number"]) in seen]
    pr_updates = await _detect_pr_updates(ctx, repo, existing_prs)
    updates_sent = await _notify_pr_updates(ctx, repo, pr_updates) if pr_updates else 0

    all_sent = (delivered == len(fresh)) and (updates_sent == len(pr_updates))
    if new_etag and all_sent:
        await ctx.db.kv_set(f"github:etag:{repo}", new_etag)

    await ctx.db.kv_set(f"github:last_check:{repo}", str(time.time()))
    await ctx.db.kv_set(f"github:last_error:{repo}", "")
    combined_found = fresh + [(it, f"pr:{lbl}") for it, lbl in pr_updates]
    await _record_check(ctx, repo, "updated" if combined_found else "unchanged", found=combined_found)
    return combined_found


# ---------------------------------------------------------------- 优秀项目推荐雷达


async def _load_interest_profile(ctx: PluginContext) -> dict[str, Any]:
    raw = await ctx.db.kv_get("github:interest_profile")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    return {"languages": ["Python", "Kotlin"], "topics": [], "domains": ["ai-agent", "automation"], "repo_count": 0}


def _build_discover_queries(profile: dict[str, Any], focus: str = "") -> list[tuple[str, str]]:
    """构造多角度高质量搜索词（返回 [(展示标签, GitHub Search query), ...]）。"""
    pushed_after = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")
    base = f"stars:>=300 pushed:>={pushed_after} archived:false fork:false"

    clean_focus = " ".join((focus or "").strip().split())[:60]
    if clean_focus:
        return [(clean_focus, f"{clean_focus} {base}")]

    queries: list[tuple[str, str]] = []
    for topic in (profile.get("topics") or ())[:4]:
        queries.append((f"主题 {topic}", f"topic:{topic} {base}"))
    domain_search = {
        "ai-agent": ("AI Agent / LLM", "topic:ai-agent OR topic:llm-agent"),
        "android": ("Android / Compose", "language:Kotlin topic:jetpack-compose OR topic:android"),
        "python": ("Python 工程与工具", "language:Python topic:fastapi OR topic:asyncio OR topic:cli"),
        "automation": ("自动化与效率", "topic:automation OR topic:browser-automation"),
        "web-ui": ("Web 界面与可视化", "topic:dashboard OR topic:ui-components"),
        "cli-devtools": ("开发与终端效率工具", "topic:cli OR topic:developer-tools"),
    }
    for domain in (profile.get("domains") or ()):
        if domain in domain_search:
            label, expr = domain_search[domain]
            queries.append((label, f"({expr}) {base}"))
    for lang in (profile.get("languages") or ())[:3]:
        if lang and lang.lower() not in {"html", "css"}:
            queries.append((f"{lang} 热门活跃项目", f"language:{lang} {base}"))
    if not queries:
        queries.append(("综合开源精选", f"topic:developer-tools {base}"))
    return queries


async def _recommended_set(ctx: PluginContext) -> set[str]:
    rows = await ctx.db.query("SELECT full_name FROM github_recommended_seen")
    return {str(r["full_name"]).casefold() for r in rows}


async def _search_candidates(
    ctx: PluginContext, session: aiohttp.ClientSession, query: str
) -> list[dict[str, Any]]:
    params = {"q": query, "sort": "stars", "order": "desc", "per_page": "20"}
    try:
        async with ctx.guardrails.request(_API, operation="github", billable=False):
            async with session.get(f"{_API}/search/repositories", headers=_headers(), params=params, allow_redirects=False) as resp:
                if resp.status in (301, 302, 307, 308, 403, 422):
                    log.warning("GitHub 项目搜索返回 HTTP %s (q=%s)", resp.status, query[:80])
                    return []
                resp.raise_for_status()
                payload = await _read_bounded_json(resp)
    except GuardrailBlocked:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        log.warning("GitHub 项目搜索失败: %s", exc)
        return []
    items = payload.get("items") if isinstance(payload, dict) else []
    return [it for it in items if isinstance(it, dict)]


async def discover_projects(
    ctx: PluginContext, *, topic: str = "", limit: int = 3, mark_seen: bool = False
) -> dict[str, Any]:
    """基于主人仓库画像（或指定方向）检索未推荐过的优秀活跃开源项目。"""
    cap = max(1, min(int(limit), 5))
    async with _gh_session(25) as session:
        synced = await _sync_owner_repos(ctx, session, force=False)
        profile = await _load_interest_profile(ctx)
        own_names = {str(r.get("full_name") or "").casefold() for r in synced}
        own_names.update(r.casefold() for r in _explicit_repos())
        owner_login = _owner_username().casefold()
        already_rec = await _recommended_set(ctx)

        queries = _build_discover_queries(profile, focus=topic)
        cursor_raw = await ctx.db.kv_get("github:discover_cursor")
        cursor = int(cursor_raw) if (cursor_raw and cursor_raw.isdigit()) else 0
        ordered_queries = queries[cursor % len(queries):] + queries[: cursor % len(queries)]

        chosen: list[dict[str, Any]] = []
        used_label = ordered_queries[0][0]
        seen_batch: set[str] = set()
        for label, q in ordered_queries[:3]:
            raw_list = await _search_candidates(ctx, session, q)
            for item in raw_list:
                full_name = str(item.get("full_name") or "").strip()
                if not full_name:
                    continue
                low = full_name.casefold()
                if low in own_names or low in already_rec or low in seen_batch:
                    continue
                if owner_login and low.startswith(owner_login + "/"):
                    continue
                desc = str(item.get("description") or "").strip()
                if not desc:
                    continue
                seen_batch.add(low)
                chosen.append({
                    "full_name": full_name,
                    "description": desc[:220],
                    "stars": int(item.get("stargazers_count") or 0),
                    "language": str(item.get("language") or ""),
                    "topics": [str(t) for t in (item.get("topics") or ())[:6]],
                    "url": str(item.get("html_url") or f"https://github.com/{full_name}"),
                    "pushed_at": str(item.get("pushed_at") or "")[:10],
                    "matched_angle": label,
                })
                if len(chosen) >= cap:
                    used_label = label
                    break
            if len(chosen) >= cap:
                break

        if not topic:
            await ctx.db.kv_set("github:discover_cursor", str((cursor + 1) % max(1, len(queries))))

        if mark_seen and chosen:
            now = time.time()
            for item in chosen:
                await ctx.db.execute(
                    "INSERT OR IGNORE INTO github_recommended_seen(full_name, stars, language, reason, recommended_at) "
                    "VALUES(?,?,?,?,?)",
                    (item["full_name"], item["stars"], item["language"], item["matched_angle"], now),
                )

    return {"profile": profile, "angle": used_label, "projects": chosen}


async def _render_recommendation(ctx: PluginContext, project: dict[str, Any], profile: dict[str, Any]) -> str:
    """用「心」的自然口语组织 2 句推荐理由；LLM 不可用时平滑回退简明人话版。"""
    fallback = (
        f"翻到一个挺值得看的项目：{project['full_name']}（{project['language'] or '开源'}，{project['stars']}★）。\n"
        f"{project['description']}\n"
        f"{project['url']}"
    )
    llm = getattr(ctx, "llm", None)
    if llm is None or getattr(llm, "mock", True):
        return fallback
    langs = "、".join((profile.get("languages") or ())[:3]) or "你平时的开发方向"
    prompt = (
        "你是「心」，正在 QQ 私聊里顺手给对方分享一个你刚翻到的优秀开源项目。\n"
        "要求：像熟人分享好东西一样用 2 句自然中文口语，说清它解决什么痛点、为什么跟对方的技术方向搭边；"
        "不要用 Markdown 加粗、不要用项目符号列表、不要用「总而言之」或客服口吻。最后另起一行附上项目链接。\n"
        f"对方常用语言/方向：{langs}\n"
        f"项目信息：{json.dumps(project, ensure_ascii=False)}"
    )
    try:
        reply = await llm.chat(
            [{"role": "user", "content": prompt}],
            model=settings.llm_chat_model,
            temperature=0.7,
            session_id="github:discover",
            thinking_disabled=True,
        )
        clean = (reply or "").strip()
        if clean:
            if project["url"] not in clean:
                clean += f"\n{project['url']}"
            return clean
    except GuardrailBlocked:
        raise
    except Exception:
        log.debug("生成 GitHub 项目推荐文案失败，回退简版", exc_info=True)
    return fallback


async def _maybe_send_daily_recommendation(ctx: PluginContext) -> bool:
    if not settings.github_discover_enabled:
        return False
    channel = _target_channel()
    if channel is None or not await _bg_channel_enabled(ctx, channel):
        return False
    now = time.time()
    now_local = clock.now_local()
    if now_local.hour < int(settings.github_discover_hour):
        return False
    last_raw = await ctx.db.kv_get("github:last_discover_at")
    if last_raw:
        try:
            if now - float(last_raw) < max(6, int(settings.github_discover_interval_hours)) * 3600:
                return False
        except ValueError:
            pass
    res = await discover_projects(ctx, limit=1, mark_seen=False)
    projects = res.get("projects") or []
    if not projects:
        return False
    project = projects[0]
    text = await _render_recommendation(ctx, project, res.get("profile") or {})
    try:
        await ctx.send_text(channel, text)
    except GuardrailBlocked:
        raise
    except Exception:
        log.exception("GitHub 每日优秀项目推荐发送失败")
        return False
    await ctx.db.execute(
        "INSERT OR IGNORE INTO github_recommended_seen(full_name, stars, language, reason, recommended_at) "
        "VALUES(?,?,?,?,?)",
        (project["full_name"], project["stars"], project["language"], project["matched_angle"], now),
    )
    await ctx.db.kv_set("github:last_discover_at", str(now))
    log.info("已推送每日 GitHub 项目推荐: %s", project["full_name"])
    return True


def distill_release_notes(body: str, *, max_lines: int = 4, max_chars: int = 280) -> str:
    """确定性提炼 Release Markdown 变更要点（跳过图片/HTML 注释/空标题）。"""
    text = re.sub(r"<!--.*?-->", "", body or "", flags=re.S)
    picked: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("![") or line.startswith("<img") or line.startswith("---"):
            continue
        if re.fullmatch(r"#{1,6}\s*(?:what's changed|changelog|full changelog|release notes|更新日志|变更内容)\s*:?", line, re.I):
            continue
        if line.lower().startswith("**full changelog**:"):
            continue
        clean = re.sub(r"^#{1,6}\s*", "", line)
        clean = re.sub(r"^[-*•]\s*", "· ", clean)
        clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", clean)
        clean = re.sub(r"`([^`]+)`", r"\1", clean).strip()
        if clean:
            picked.append(clean[:110])
        if len(picked) >= max_lines:
            break
    joined = "\n".join(picked)
    return joined[:max_chars] if len(joined) > max_chars else joined


async def _poll_ci_failures(ctx: PluginContext, session: aiohttp.ClientSession, repo: str) -> list[dict[str, Any]]:
    """巡检仓库已完成 GitHub Actions 运行记录：首轮建基线，后续失败/超时立即告警。"""
    url = f"{_API}/repos/{repo}/actions/runs"
    headers = _headers()
    etag = await ctx.db.kv_get(f"github:ci_etag:{repo}")
    if etag:
        headers["If-None-Match"] = etag
    params = {"status": "completed", "per_page": "5"}
    try:
        async with ctx.guardrails.request(_API, operation="github_ci", billable=False):
            async with session.get(url, headers=headers, params=params, allow_redirects=False) as resp:
                if resp.status in (301, 302, 304, 307, 308, 403, 404):
                    return []
                resp.raise_for_status()
                payload = await _read_bounded_json(resp)
                new_etag = resp.headers.get("ETag")
    except GuardrailBlocked:
        raise
    except Exception:
        log.debug("GitHub CI 巡检失败 %s", repo, exc_info=True)
        return []
    runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
    if not isinstance(runs, list):
        return []
    baseline_key = f"github:ci_baseline:{repo}"
    is_first = (await ctx.db.kv_get(baseline_key)) != "1"
    alerted: list[dict[str, Any]] = []
    channel = _target_channel()
    all_sent = True

    for run in runs:
        if not isinstance(run, dict) or not run.get("id"):
            continue
        run_id = int(run["id"])
        exists = await ctx.db.query_one(
            "SELECT 1 FROM github_ci_seen WHERE repo=? AND run_id=?", (repo, run_id)
        )
        if exists is not None:
            continue
        workflow = str(run.get("name") or "Workflow").strip()
        branch = str(run.get("head_branch") or "").strip()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        html_url = str(run.get("html_url") or "")
        commit_msg = ""
        head_commit = run.get("head_commit")
        if isinstance(head_commit, dict):
            commit_msg = str(head_commit.get("message") or "").partition("\n")[0].strip()[:80]
        should_alert = (not is_first) and conclusion in ("failure", "timed_out")
        notified_at = 0.0
        if should_alert:
            if channel is None or not await _bg_channel_enabled(ctx, channel):
                # 基线建立后通知目标缺失或被关闭：不提前标 seen 也不推进 ETag，待配置恢复后可补发（R3-12 / R9-09）
                all_sent = False
                continue
            msg_text = (
                f"❌ GitHub CI 失败：{repo} · {workflow}"
                + (f" ({branch})" if branch else "")
                + (f"\n提交：{commit_msg}" if commit_msg else "")
                + (f"\n{html_url}" if html_url else "")
            )
            try:
                await ctx.send_text(channel, msg_text)
                notified_at = time.time()
                alerted.append({"repo": repo, "run_id": run_id, "workflow": workflow, "conclusion": conclusion, "url": html_url})
            except GuardrailBlocked:
                raise
            except Exception:
                all_sent = False
                log.exception("GitHub CI 失败提醒发送失败: %s#%s", repo, run_id)
                continue
        await ctx.db.execute(
            "INSERT OR IGNORE INTO github_ci_seen(repo,run_id,workflow,branch,conclusion,html_url,notified_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (repo, run_id, workflow, branch, conclusion, html_url, notified_at),
        )
    if is_first:
        await ctx.db.kv_set(baseline_key, "1")
    if new_etag and all_sent:
        await ctx.db.kv_set(f"github:ci_etag:{repo}", new_etag)
    return alerted


async def _poll_releases(ctx: PluginContext, session: aiohttp.ClientSession, repo: str) -> list[dict[str, Any]]:
    """巡检仓库新发布的正式/预发布 Release：首轮建基线，后续新版本提炼变更要点推送。"""
    url = f"{_API}/repos/{repo}/releases"
    headers = _headers()
    etag = await ctx.db.kv_get(f"github:rel_etag:{repo}")
    if etag:
        headers["If-None-Match"] = etag
    params = {"per_page": "3"}
    try:
        async with ctx.guardrails.request(_API, operation="github_release", billable=False):
            async with session.get(url, headers=headers, params=params, allow_redirects=False) as resp:
                if resp.status in (301, 302, 304, 307, 308, 403, 404):
                    return []
                resp.raise_for_status()
                payload = await _read_bounded_json(resp)
                new_etag = resp.headers.get("ETag")
    except GuardrailBlocked:
        raise
    except Exception:
        log.debug("GitHub Release 巡检失败 %s", repo, exc_info=True)
        return []

    if not isinstance(payload, list):
        return []
    baseline_key = f"github:rel_baseline:{repo}"
    is_first = (await ctx.db.kv_get(baseline_key)) != "1"
    alerted: list[dict[str, Any]] = []
    channel = _target_channel()
    all_sent = True

    for rel in payload:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        if not tag:
            continue
        exists = await ctx.db.query_one(
            "SELECT 1 FROM github_release_seen WHERE repo=? AND tag=?", (repo, tag)
        )
        if exists is not None:
            continue
        name = str(rel.get("name") or "").strip()
        html_url = str(rel.get("html_url") or "")
        published_at = str(rel.get("published_at") or "")
        notes = distill_release_notes(str(rel.get("body") or ""))
        notified_at = 0.0
        if not is_first:
            if channel is None or not await _bg_channel_enabled(ctx, channel):
                # 基线建立后通知目标缺失或被关闭：不提前标 seen 也不推进 ETag，待配置恢复后可补发（R3-12 / R9-09）
                all_sent = False
                continue
            title_suffix = f" · {name}" if name and name != tag else ""
            msg_text = (
                f"🚀 新版本发布：{repo} {tag}{title_suffix}"
                + (f"\n{notes}" if notes else "")
                + (f"\n{html_url}" if html_url else "")
            )
            try:
                await ctx.send_text(channel, msg_text)
                notified_at = time.time()
                alerted.append({"repo": repo, "tag": tag, "name": name, "notes": notes, "url": html_url})
            except GuardrailBlocked:
                raise
            except Exception:
                all_sent = False
                log.exception("GitHub Release 提醒发送失败: %s %s", repo, tag)
                continue
        await ctx.db.execute(
            "INSERT OR IGNORE INTO github_release_seen(repo,tag,name,html_url,published_at,notified_at) "
            "VALUES(?,?,?,?,?,?)",
            (repo, tag, name, html_url, published_at, notified_at),
        )
    if is_first:
        await ctx.db.kv_set(baseline_key, "1")
    if new_etag and all_sent:
        await ctx.db.kv_set(f"github:rel_etag:{repo}", new_etag)
    return alerted


async def _create_task_from_github(
    ctx: PluginContext,
    repo: str,
    number: int,
    *,
    priority: str = "normal",
    note: str = "",
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any]:
    clean_repo = repo.strip().strip("/")
    if not _REPO_RE.match(clean_repo) or number <= 0:
        return {"error": "请提供有效的 owner/repo 和正整数编号。"}
    url = f"{_API}/repos/{clean_repo}/issues/{number}"
    own_session = session is None
    if own_session:
        session = _gh_session(20)
    try:
        async with ctx.guardrails.request(_API, operation="github_to_task", billable=False):
            async with session.get(url, headers=_headers(), allow_redirects=False) as resp:
                if resp.status != 200:
                    return {"error": f"拉取 {clean_repo}#{number} 失败（HTTP {resp.status}）。"}
                item = await _read_bounded_json(resp)
    except GuardrailBlocked:
        raise
    except Exception as exc:
        return {"error": f"拉取 {clean_repo}#{number} 失败：{exc}"}
    finally:
        if own_session and session is not None:
            await session.close()

    if not isinstance(item, dict):
        return {"error": "GitHub 返回格式异常。"}
    is_pr = "pull_request" in item
    kind_tag = "pr" if is_pr else "issue"
    title_raw = str(item.get("title") or "").strip() or f"#{number}"
    html_url = str(item.get("html_url") or f"https://github.com/{clean_repo}/issues/{number}")
    author = str((item.get("user") or {}).get("login") or "")
    body_excerpt = " ".join(str(item.get("body") or "").split())[:260]
    desc_parts = [f"来源：GitHub {'PR' if is_pr else 'Issue'} {clean_repo}#{number}（作者 @{author}）" if author else f"来源：GitHub {clean_repo}#{number}"]
    if note.strip():
        desc_parts.append(f"备注：{note.strip()[:200]}")
    if body_excerpt:
        desc_parts.append(f"摘要：{body_excerpt}")

    store = getattr(ctx, "tasks", None)
    if not isinstance(store, TaskStore):
        store = TaskStore(ctx.db)
        await store.init()

    prio = "high" if priority == "urgent" else (priority if priority in ("low", "normal", "high") else "normal")
    actor_id = "owner"
    actor_name = "主人"
    source_channel = ""
    source_message_id = ""
    if ctx.msg is not None:
        actor_name = ctx.msg.sender_name or "主人"
        source_channel = ctx.msg.channel.key()
        source_message_id = ctx.msg.id
        if getattr(ctx, "person_id_of", None) is not None:
            actor_id = await ctx.person_id_of(ctx.msg)
    task, created = await store.create_or_get_by_external_url(
        html_url,
        title=f"[{clean_repo}#{number}] {title_raw}"[:120],
        description="\n".join(desc_parts),
        priority=prio,
        created_by=actor_id,
        created_by_name=actor_name,
        source="github",
        source_message_id=source_message_id,
        source_channel=source_channel,
        tags=["github", kind_tag, clean_repo.split("/")[-1][:24]],
    )
    if not created:
        return {"deduplicated": True, "task_id": task["id"], "title": task["title"], "url": html_url}
    return {"created": True, "task_id": task["id"], "title": task["title"], "url": html_url, "kind": kind_tag}


async def _poll_once(ctx: PluginContext, *, force_sync: bool = False) -> list[tuple[str, dict, str]]:
    async with _poll_lock:
        results: list[tuple[str, dict, str]] = []
        async with _gh_session(30) as session:
            await _sync_owner_repos(ctx, session, force=force_sync)
            repos = await _active_repos(ctx)
            if not repos:
                return []
            for repo in repos:
                try:
                    fresh = await _poll_repo(ctx, session, repo)
                    await _poll_ci_failures(ctx, session, repo)
                    await _poll_releases(ctx, session, repo)
                except GuardrailBlocked:
                    await _record_check(ctx, repo, "failed", error="请求被运行策略阻止")
                    raise
                results.extend((repo, item, kind) for item, kind in fresh)
        return results


async def _loop(ctx: PluginContext) -> None:
    while True:
        try:
            await _poll_once(ctx)
            await _maybe_send_daily_recommendation(ctx)
        except asyncio.CancelledError:
            raise
        except GuardrailBlocked as exc:
            log.info("GitHub 轮询已暂停：%s", exc)
        except Exception:
            log.exception("GitHub 轮询异常")
        await asyncio.sleep(max(60, int(settings.github_poll_min) * 60))


async def _status_lines(ctx: PluginContext) -> list[str]:
    repos = await _active_repos(ctx)
    owner = _owner_username()
    if not repos and not owner:
        return ["GitHub 监控未配置：请设置 BOTHEART_GITHUB_OWNER_USERNAME 或 BOTHEART_GITHUB_REPOS"]
    target = _target_channel()
    profile = await _load_interest_profile(ctx)
    lines = [
        f"GitHub 监控：{len(repos)} 个仓库" + (f"（自动同步 {owner}，每 {settings.github_repo_sync_hours}h 刷新）" if owner else ""),
        f"轮询间隔：{settings.github_poll_min} 分钟 ｜ 通知：{target.key() if target else '未配置'} ｜ Token：{'已配置' if _github_token() else '未配置'}",
        f"项目推荐：{'开启' if settings.github_discover_enabled else '关闭'}（画像：{'/'.join((profile.get('languages') or [])[:3]) or '待同步'}）",
    ]
    for repo in repos[:12]:
        last = await ctx.db.kv_get(f"github:last_check:{repo}")
        err = await ctx.db.kv_get(f"github:last_error:{repo}")
        when = datetime.fromtimestamp(float(last)).strftime("%m-%d %H:%M") if last else "尚未检查"
        line = f"- {repo}：上次检查 {when}"
        if err:
            line += f"（错误：{err}）"
        lines.append(line)
    if len(repos) > 12:
        lines.append(f"……另有 {len(repos) - 12} 个仓库也在监控中")
    return lines


@plugin.tool(
    "github_monitor_status",
    description=(
        "只读查询 BotHeart 配置的 GitHub 仓库监控状态、自动同步的仓库数与最近检查结果。"
        "用于「还在监控吗」「上一次检查到了什么」。仅拥有者可用。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo": {"type": "string", "description": "可选 owner/repo；省略查看全部配置"},
        },
        "additionalProperties": False,
    },
)
async def monitor_status(ctx: PluginContext, repo: str = "") -> str:
    if not await _is_owner_private_msg(ctx, ctx.msg):
        return json.dumps({"error": "仅拥有者私聊可查看 GitHub 监控状态。"}, ensure_ascii=False)
    configured = await _active_repos(ctx)
    requested = repo.strip().casefold()
    selected = [item for item in configured if not requested or item.casefold() == requested]
    rows = []
    for item in selected[:30]:
        raw = await ctx.db.kv_get(f"github:last_result:{item}")
        result: dict[str, Any] | None = None
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    result = parsed
            except ValueError:
                result = None
        if result is None:
            last = await ctx.db.kv_get(f"github:last_check:{item}")
            error = await ctx.db.kv_get(f"github:last_error:{item}")
            result = {
                "state": "legacy_error" if error else "legacy_check" if last else "never_checked",
                "checked_at": float(last) if last and not error else None,
            }
        rows.append({"repo": item, **result})
    return json.dumps(
        {
            "configured": bool(configured or _owner_username()),
            "owner_username": _owner_username(),
            "monitored_count": len(configured),
            "monitored": bool(selected),
            "poll_minutes": settings.github_poll_min,
            "discover_enabled": settings.github_discover_enabled,
            "notifications_configured": _target_channel() is not None,
            "repositories": rows,
        },
        ensure_ascii=False,
    )


@plugin.tool(
    "github_discover",
    description=(
        "按主人的 GitHub 仓库技术栈（或指定主题/方向）发现高质量活跃开源项目，自动过滤已推荐过的仓库。"
        "用于用户问「推荐几个好项目」「有没有值得看的开源项目」。仅拥有者可用。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "topic": {"type": "string", "description": "可选关注方向，例如 android、ai agent、fastapi；留空按主人仓库自动推荐"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3},
        },
        "additionalProperties": False,
    },
)
async def tool_discover(ctx: PluginContext, topic: str = "", limit: int = 3) -> str:
    if not await _is_owner_private_msg(ctx, ctx.msg):
        return json.dumps({"error": "仅拥有者私聊可使用项目推荐雷达。"}, ensure_ascii=False)
    res = await discover_projects(ctx, topic=topic, limit=limit, mark_seen=True)
    return json.dumps(res, ensure_ascii=False)


@plugin.tool(
    "github_to_task",
    description=(
        "把指定的 GitHub Issue 或 PR 一键转为 BotHeart 任务板待办（自动拉取标题、链接、摘要并去重）。"
        "用于用户说「把这个 PR 记到任务板」「把 owner/repo#12 转成待办」。仅拥有者可用。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo": {"type": "string", "description": "仓库名 owner/repo，例如 kindness314/BotHeart"},
            "number": {"type": "integer", "minimum": 1, "description": "Issue 或 PR 编号"},
            "priority": {"type": "string", "enum": ["low", "normal", "high"], "default": "normal"},
            "note": {"type": "string", "description": "可选补充备注"},
        },
        "required": ["repo", "number"],
        "additionalProperties": False,
    },
)
async def tool_github_to_task(
    ctx: PluginContext, repo: str, number: int, priority: str = "normal", note: str = ""
) -> str:
    if not await _is_owner_private_msg(ctx, ctx.msg):
        return json.dumps({"error": "仅拥有者私聊可将 GitHub 条目转入任务板。"}, ensure_ascii=False)
    res = await _create_task_from_github(ctx, repo, number, priority=priority, note=note)
    return json.dumps(res, ensure_ascii=False)


@plugin.command("github", aliases=("gh",), description="GitHub 监控状态 / 立即检查 / 同步仓库 / 推荐项目 / 转任务板", permission="owner")
async def cmd_github(ctx: PluginContext, msg, args: str):
    if not await _is_owner_private_msg(ctx, msg):
        return "只有主人在私聊中可操作 GitHub 监控"
    raw = (args or "").strip()
    parts = raw.split(None, 1)
    action = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if action in ("task", "转任务", "待办"):
        match = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)(?:\s+(.*))?", rest)
        if not match:
            return "用法：/github task owner/repo#编号 [备注]"
        res = await _create_task_from_github(ctx, match.group(1), int(match.group(2)), note=(match.group(3) or ""))
        if "error" in res:
            return res["error"]
        if res.get("deduplicated"):
            return f"该条目已在任务板中：{res['task_id']} {res['title']}"
        return f"已转入任务板：{res['task_id']} {res['title']}\n{res['url']}"

    if action in ("check", "检查", "now"):
        fresh = await _poll_once(ctx)
        if not fresh:
            return "检查完成，没有新的 Issue / PR 或状态变动"
        return f"检查完成，发现 {len(fresh)} 条新动态：\n" + "\n".join(
            f"- {repo}#{item.get('number')} ({kind}) {item.get('title') or ''}" for repo, item, kind in fresh[:10]
        )
    if action in ("sync", "同步"):
        async with _gh_session(30) as session:
            synced = await _sync_owner_repos(ctx, session, force=True)
        profile = await _load_interest_profile(ctx)
        langs = "、".join((profile.get("languages") or [])[:4]) or "待识别"
        return f"已同步 {len(synced)} 个活跃仓库，提炼出的常用技术栈：{langs}。"
    if action in ("recommend", "rec", "推荐"):
        res = await discover_projects(ctx, topic=rest, limit=1, mark_seen=True)
        projects = res.get("projects") or []
        if not projects:
            return "这次没翻到合适且未推荐过的新项目，换个方向或稍后再试。"
        return await _render_recommendation(ctx, projects[0], res.get("profile") or {})
    return "\n".join(await _status_lines(ctx))


@plugin.setup
async def setup(ctx: PluginContext) -> None:
    global _task
    if hasattr(ctx.db, "execute_schema"):
        await ctx.db.execute_schema(_SCHEMA)
    else:
        await ctx.db.conn.executescript(_SCHEMA)
        await ctx.db.conn.commit()
    if _task and not _task.done():
        _task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _task
        _task = None
    if not _has_monitor_source():
        log.warning("GitHub 监控已启用但未配置 BOTHEART_GITHUB_OWNER_USERNAME 或 BOTHEART_GITHUB_REPOS，跳过轮询")
        return
    _task = asyncio.create_task(_loop(ctx), name="github-watch")
    log.info(
        "GitHub 监控启动：owner=%s, explicit=%d, poll=%sm, discover=%s",
        _owner_username() or "-",
        len(_explicit_repos()),
        settings.github_poll_min,
        settings.github_discover_enabled,
    )


@plugin.teardown
async def teardown(ctx: PluginContext) -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await _task
    _task = None
