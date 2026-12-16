"""Read public GitHub repository metadata and the latest published release."""
from __future__ import annotations

import json
import re
import time
from collections import OrderedDict
from pathlib import Path

import httpx

from botheart.config import settings
from botheart.guardrails import GuardrailBlocked
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChannelType

plugin = BotPlugin(name="github_read", description="查询公开 GitHub 仓库和最新 release")

_API = "https://api.github.com"
_TIMEOUT = 15.0
_MAX_BODY = 1024 * 1024
_CACHE_TTL_S = 300.0
_CACHE_MAX = 128
_GITHUB_CACHE: OrderedDict[str, tuple[float, str]] = OrderedDict()
_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", re.ASCII)
_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}", re.ASCII)
_PARAMETERS = {
    "type": "object",
    "properties": {
        "owner": {"type": "string", "description": "GitHub 用户或组织名，例如 NapNeko"},
        "repo": {"type": "string", "description": "仓库名，例如 NapCatQQ"},
    },
    "required": ["owner", "repo"],
}
_REPOSITORY_FIELDS = (
    "full_name", "description", "html_url", "homepage", "language", "license",
    "stargazers_count", "forks_count", "open_issues_count", "default_branch",
    "created_at", "updated_at", "pushed_at", "archived", "topics",
)
_RELEASE_FIELDS = (
    "tag_name", "name", "body", "html_url", "published_at", "created_at",
    "prerelease", "draft", "assets",
)


def _resolve_github_token() -> str:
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


def _result(**values) -> str:
    return json.dumps(values, ensure_ascii=False)


async def _lookup(ctx: PluginContext, owner: str, repo: str, release: bool, recent: bool = False) -> str:
    if (not isinstance(owner, str) or not isinstance(repo, str)
            or not _OWNER.fullmatch(owner) or not _REPO.fullmatch(repo)
            or repo in {".", ".."}):
        return _result(error="无效的 GitHub owner 或 repo；只接受仓库名称，不接受 URL。")

    url = f"{_API}/repos/{owner}/{repo}" + ("/releases?per_page=3" if recent else "/releases/latest" if release else "")
    is_owner_private = False
    if (
        ctx is not None
        and ctx.msg is not None
        and ctx.msg.channel.channel_type == ChannelType.PRIVATE
        and not ctx.msg.is_self
    ):
        try:
            is_owner_private = bool(await ctx.is_owner(ctx.msg))
        except Exception:
            is_owner_private = False
    token = _resolve_github_token() if is_owner_private else ""
    cache_key = ("auth" if token else "anon", url)
    now = time.monotonic()
    cached = _GITHUB_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < _CACHE_TTL_S:
        _GITHUB_CACHE.move_to_end(cache_key)
        return cached[1]
    try:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "BotHeart", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        async with ctx.guardrails.request(_API, operation="github_read", billable=False):
            async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False) as client:
                target_url = url
                body: bytearray | None = None
                for _hop in range(4):
                    async with client.stream("GET", target_url, headers=headers) as response:
                        if response.status_code in (301, 302, 307, 308):
                            loc = response.headers.get("location", "").strip()
                            if loc:
                                next_u = httpx.URL(target_url).join(loc)
                                if (
                                    next_u.scheme == "https"
                                    and (next_u.host or "").lower() == "api.github.com"
                                    and next_u.port in (None, 443)
                                    and not next_u.userinfo
                                ):
                                    target_url = str(next_u)
                                    continue
                        if response.status_code != 200:
                            return _result(source=url, error=f"GitHub API HTTP {response.status_code} {response.reason_phrase}")
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(body) + len(chunk) > _MAX_BODY:
                                return _result(source=url, error=f"GitHub API 响应超过 {_MAX_BODY} 字节限制")
                            body.extend(chunk)
                        break
                if body is None:
                    return _result(source=url, error="GitHub API 重定向次数过多")
        payload = json.loads(body)
        if recent:
            if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
                return _result(source=url, error="GitHub API 返回的发布列表格式非法")
            res = _result(source=url, data=[{key: item[key] for key in _RELEASE_FIELDS if key in item} for item in payload[:3]])
        else:
            if not isinstance(payload, dict):
                return _result(source=url, error="GitHub API 返回的 JSON 不是对象")
            fields = _RELEASE_FIELDS if release else _REPOSITORY_FIELDS
            res = _result(source=url, data={key: payload[key] for key in fields if key in payload})
        _GITHUB_CACHE[cache_key] = (time.monotonic(), res)
        if len(_GITHUB_CACHE) > _CACHE_MAX:
            _GITHUB_CACHE.popitem(last=False)
        return res
    except GuardrailBlocked:
        raise
    except (httpx.HTTPError, ValueError, UnicodeError) as exc:
        return _result(source=url, error=f"GitHub API 请求失败：{type(exc).__name__}")


@plugin.tool(
    "github_repository",
    description="查询公开 GitHub 仓库元数据，例如 NapNeko/NapCatQQ；返回结构化数据和来源。",
    parameters=_PARAMETERS,
)
async def _github_repository(ctx: PluginContext, owner: str = "", repo: str = "") -> str:
    return await _lookup(ctx, owner, repo, False)


@plugin.tool(
    "github_latest_release",
    description="查询公开 GitHub 仓库最新正式 release，例如 NapNeko/NapCatQQ；返回结构化数据和来源。",
    parameters=_PARAMETERS,
)
async def _github_latest_release(ctx: PluginContext, owner: str = "", repo: str = "") -> str:
    return await _lookup(ctx, owner, repo, True)


@plugin.tool(
    "github_recent_releases",
    description="查询公开 GitHub 仓库最近三个 release（包括预发布），例如 NapNeko/NapCatQQ。",
    parameters=_PARAMETERS,
)
async def _github_recent_releases(ctx: PluginContext, owner: str = "", repo: str = "") -> str:
    return await _lookup(ctx, owner, repo, True, recent=True)
