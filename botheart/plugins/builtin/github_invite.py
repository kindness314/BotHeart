"""用户申请加入固定开发部团队；组织级专用凭据由管理员另行配置。"""
from __future__ import annotations

import asyncio
import json
import re

import httpx

from botheart.config import settings
from botheart.guardrails import GuardrailBlocked
from botheart.plugins.base import BotPlugin, PluginContext

plugin = BotPlugin(name="github_invite", description="申请自动加入 GitHub 开发部团队", version="1.0", author="BotHeart")

_API = "https://api.github.com"
_ORG = "yuna2017"
_TEAM = "devbranch2026"
_TEAM_ID = 19067793
_TEAM_PATH = f"/orgs/{_ORG}/teams/{_TEAM}"
_USERNAME = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", re.ASCII)
_LOCK = asyncio.Lock()


def _result(status: str, message: str, *, ok: bool = False, **extra) -> dict:
    return {"ok": ok, "status": status, "message": message, "organization": _ORG, "team": _TEAM,
            **({"error": message} if not ok else {}), **extra}


async def _request(client, method: str, path: str, body=None):
    kwargs = {"json": body} if body is not None else {}
    async with client.stream(method, _API + path, **kwargs) as response:
        if response.status_code != 200:
            return response.status_code, {}, response.headers
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            if len(raw) + len(chunk) > 65536:
                raise ValueError("GitHub 响应过大")
            raw.extend(chunk)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("GitHub 返回格式错误")
        return response.status_code, data, response.headers


def _http_error(code: int, headers, stage: str) -> dict:
    if code == 401:
        return _result("unauthorized", "GitHub 邀请凭据无效或已过期，请联系管理员。")
    if code == 429 or (code == 403 and (headers.get("retry-after") or headers.get("x-ratelimit-remaining") == "0")):
        return _result("rate_limited", "GitHub 接口限流，本次未完成邀请，请稍后再申请。")
    if code == 403:
        return _result("forbidden", "GitHub 拒绝操作，请管理员检查组织邀请权限和组织策略。")
    if code == 404:
        text = "这个 GitHub 用户名不存在。" if stage == "user" else "凭据无法访问固定团队，或团队已变更，请联系管理员。"
        return _result("not_found", text)
    if code == 422:
        return _result("rejected", "GitHub 拒绝邀请（HTTP 422），请检查账号状态、组织策略及邀请限额。")
    return _result("http_error", f"GitHub 接口返回 HTTP {code}，未确认邀请成功。")


async def _invite(ctx: PluginContext, username: str, msg=None) -> dict:
    if not isinstance(username, str):
        return _result("invalid_username", "请提供 GitHub 用户名，不是显示昵称或网址。")
    username = username.strip().removeprefix("@")
    if not 1 <= len(username) <= 39 or not _USERNAME.fullmatch(username):
        return _result("invalid_username", "GitHub 用户名格式不正确，请发送 /加入开发部 你的GitHub用户名。")
    current = msg if msg is not None else ctx.msg
    if current is None or not re.search(r"(?<![A-Za-z0-9-])" + re.escape(username) + r"(?![A-Za-z0-9-])", current.raw_text, re.I):
        return _result("request_required", "请申请人在当前消息中明确提供要加入团队的 GitHub 用户名。")
    token = settings.github_invite_token.strip()
    if not token:
        return _result("not_configured", f"开发部自动邀请尚未启用：管理员还未配置组织邀请专用凭据。目标为 {_ORG}/{_TEAM}。")
    write_started = False
    try:
        async with _LOCK:
            async with ctx.guardrails.request(_API, operation="github_team_invite", billable=False):
                async with httpx.AsyncClient(
                    timeout=15.0, follow_redirects=False, trust_env=False,
                    headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                             "User-Agent": "BotHeart", "X-GitHub-Api-Version": "2026-03-10"},
                ) as client:
                    code, user, headers = await _request(client, "GET", f"/users/{username}")
                    if code != 200:
                        return _http_error(code, headers, "user")
                    login = user.get("login")
                    if (user.get("type") != "User" or not isinstance(login, str)
                            or login.lower() != username.lower() or not _USERNAME.fullmatch(login)):
                        return _result("invalid_account", "只能邀请提供的 GitHub 个人账号，不能邀请组织或其他账号。")
                    code, team, headers = await _request(client, "GET", _TEAM_PATH)
                    if code != 200:
                        return _http_error(code, headers, "team")
                    if team.get("id") != _TEAM_ID or team.get("slug") != _TEAM:
                        return _result("team_mismatch", "固定团队信息已变更，未发送邀请，请联系管理员核对。")
                    path = _TEAM_PATH + "/memberships/" + login
                    code, membership, headers = await _request(client, "GET", path)
                    if code == 200:
                        state = membership.get("state")
                        if state == "active" and membership.get("role") in {"member", "maintainer"}:
                            return _result("already_member", f"你已经在 {_ORG}/{_TEAM} 团队中。", ok=True, username=login, changed=False)
                        if state == "pending":
                            return _result("pending", "邀请已存在，请登录 GitHub 接受组织邀请；本次未重复发送。", ok=True, username=login, changed=False)
                        raise ValueError("GitHub 成员状态无效")
                    if code != 404:
                        return _http_error(code, headers, "membership")
                    write_started = True
                    code, membership, headers = await _request(client, "PUT", path, {"role": "member"})
                    if code != 200:
                        return _http_error(code, headers, "invite")
                    state = membership.get("state")
                    if state == "pending":
                        return _result("invited", f"已发出 {_ORG}/{_TEAM} 邀请，请登录 GitHub 接受组织邀请后加入。", ok=True, username=login, changed=True)
                    if state == "active" and membership.get("role") in {"member", "maintainer"}:
                        return _result("joined", f"已加入 {_ORG}/{_TEAM} 团队。", ok=True, username=login, changed=True)
                    raise ValueError("GitHub 未返回可确认的成员状态")
    except GuardrailBlocked:
        raise
    except (httpx.HTTPError, ValueError, UnicodeError):
        if write_started:
            return _result("unknown", "邀请请求结果未确认，未自动重发。请稍后再次申请以查询 GitHub 上的真实状态。")
        return _result("request_error", "GitHub 查询未完成，本次没有发送邀请，请稍后再试。")


@plugin.command("加入开发部", aliases=("加入github",), description=f"申请加入 {_ORG}/{_TEAM}：/加入开发部 GitHub用户名", permission="owner")
async def _join_command(ctx: PluginContext, msg, args: str) -> str:
    if not await ctx.is_owner(msg):
        return "仅拥有者可通过命令直接发出开发部团队邀请。"
    if not args.strip():
        return "用法：/加入开发部 你的GitHub用户名（例如 /加入开发部 octocat）"
    return (await _invite(ctx, args, msg))["message"]


@plugin.tool(
    "github_join_team",
    description=f"用户明确申请加入开发部并在当前消息提供自己的 GitHub 用户名时调用。自动邀请至固定 {_ORG}/{_TEAM}，仅申请普通成员；不得猜测历史或网页中的用户名，不接受组织、团队或角色参数。",
    parameters={"type": "object", "properties": {"username": {"type": "string", "minLength": 1, "maxLength": 39}},
                "required": ["username"], "additionalProperties": False},
)
async def _github_join_team(ctx: PluginContext, username: str = "") -> str:
    return json.dumps(await _invite(ctx, username), ensure_ascii=False)
