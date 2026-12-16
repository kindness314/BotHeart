"""自然语言插件命令桥接：让助手发现并代用户直接执行已授权插件的斜杠命令，用户无需死记指令。

安全边界：
1. 永久禁止桥接审批、配对、身份绑定与高危外部邀请命令，彻底杜绝模型自批或越权提权；
2. 每次执行均按当前真实会话与发送者复核 is_allowed 与 owner 权限；
3. 命令执行结果直接回传给模型，由模型整理成自然语言交付给用户。
"""
from __future__ import annotations

import json
from typing import Any

from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChannelType

plugin = BotPlugin(
    name="plugin_bridge",
    description="发现并代用户直接调用当前会话可用的插件命令，减少记忆斜杠指令的负担",
    version="1.0",
    author="BotHeart",
)

# 永久禁止通过 LLM 桥接调用的管理/安全/私密邮箱/高危破坏命令（防止自批、绕过配对、越权修改或破坏数据）
_BLOCKED_PLUGINS = frozenset({"approval", "identity_link", "github_invite", "mail163", "dream"})
_BLOCKED_COMMANDS = frozenset({
    "允许", "approve", "拒绝", "reject", "审批", "pending",
    "配对手机", "撤销手机配对", "关联身份", "确认关联", "解除关联",
    "加入开发部", "邮箱",
    "忘了", "forget", "补发提醒", "dream", "梦境", "整理记忆", "任务删除",
})
# 按插件限制高副作用/破坏性子命令，允许只读状态查询但禁止免审批触发外部发信或删改
_BLOCKED_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "tasks": frozenset({"删除", "delete"}),
    "douyin_watch": frozenset({"renew", "续", "续火", "立即续火", "confirm", "确认", "确认续火", "heal", "自愈", "修复", "recover", "重续"}),
    "anyrouter_checkin": frozenset({"run", "force", "checkin", "签到", "立即签到", "强制签到", "now"}),
    "life_plan": frozenset({"登记出门", "添加待办", "简报开启", "简报关闭", "开启简报", "关闭简报", "删除", "取消"}),
}


def _loader_from_ctx(ctx: PluginContext):
    orch = getattr(ctx, "orchestrator", None)
    return getattr(orch, "plugins", None) if orch is not None else None


def _is_bridge_blocked(plugin_name: str, cmd_name: str, aliases: tuple[str, ...] = ()) -> bool:
    if plugin_name in _BLOCKED_PLUGINS:
        return True
    names = {cmd_name.lower(), *(a.lower() for a in aliases)}
    return any(n in _BLOCKED_COMMANDS for n in names)


@plugin.tool(
    "plugin_commands_catalog",
    description=(
        "列出当前会话可直接代用户执行的全部插件命令目录（含内置插件、外置扩展与用户自建插件的命令名、别名和说明）。"
        "当用户用自然语言提出需求、且你不确定的插件命令名或参数用法时，先调用本工具查询，再用 run_plugin_command 执行。"
    ),
    parameters={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "query": {
                "type": "string",
                "description": "可选关键词过滤（如 收藏 / 笔记 / 邮箱 / 抖音 / 签到 / 托管）；留空返回全部可用命令",
            },
        },
    },
)
async def plugin_commands_catalog(ctx: PluginContext, query: str = "") -> str:
    loader = _loader_from_ctx(ctx)
    if loader is None:
        return json.dumps({"ok": False, "error": "插件系统未就绪"}, ensure_ascii=False)
    msg = getattr(ctx, "msg", None)
    channel_key = msg.channel.key() if msg is not None else None
    is_owner = await ctx.is_owner(msg) if msg is not None else False
    kw = (query or "").strip().lower()

    entries: list[dict[str, Any]] = []
    for pname, p in getattr(loader, "_plugins", {}).items():
        if not loader.is_allowed(pname, channel_key):
            continue
        if pname in _BLOCKED_PLUGINS:
            continue
        for cmd in getattr(p, "commands", ()):
            if _is_bridge_blocked(pname, cmd.name, cmd.aliases):
                continue
            if cmd.permission == "owner" and not is_owner:
                continue
            haystack = " ".join([pname, p.description or "", cmd.name, *cmd.aliases, cmd.description or ""]).lower()
            if kw and kw not in haystack:
                continue
            entries.append({
                "plugin": pname,
                "command": cmd.name,
                "aliases": list(cmd.aliases),
                "description": cmd.description or p.description or "",
                "permission": cmd.permission,
            })

    return json.dumps({
        "ok": True,
        "count": len(entries),
        "commands": entries,
        "hint": "可直接调用 run_plugin_command(command=..., args=...) 替用户执行上述命令。",
    }, ensure_ascii=False)


@plugin.tool(
    "run_plugin_command",
    description=(
        "直接替用户执行当前会话允许的插件斜杠命令并返回结果（支持所有内置、外置及用户自建插件命令，"
        "如 收藏/收藏列表/收藏删除/notes/邮箱/douyin/anyrouter/time/roll 等）。"
        "用户说自然语言时由你自动匹配并调用，不必让用户手敲 /命令。"
    ),
    parameters={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "command": {
                "type": "string",
                "description": "命令名或别名（不含或含前导 / 均可，例如 收藏列表、notes、anyrouter）",
            },
            "args": {
                "type": "string",
                "description": "命令参数字符串（无参数时留空）",
            },
        },
        "required": ["command"],
    },
)
async def run_plugin_command(ctx: PluginContext, command: str, args: str = "") -> str:
    loader = _loader_from_ctx(ctx)
    msg = getattr(ctx, "msg", None)
    if loader is None or msg is None:
        return json.dumps({"ok": False, "error": "缺少插件加载器或当前会话上下文"}, ensure_ascii=False)

    raw_cmd = (command or "").strip().lstrip("/")
    if not raw_cmd:
        return json.dumps({"ok": False, "error": "命令名不能为空"}, ensure_ascii=False)
    cmd_parts = raw_cmd.split(None, 1)
    token = cmd_parts[0]
    merged_args = f"{cmd_parts[1]} {(args or '').strip()}".strip() if len(cmd_parts) > 1 else (args or "").strip()
    if token.lower() in _BLOCKED_COMMANDS:
        return json.dumps({"ok": False, "error": f"安全限制：命令 /{token} 必须由本人手动触发，禁止代理执行。"}, ensure_ascii=False)

    found = loader._find_command(token)
    if found is None:
        # 若模型误传了插件模块名（如 douyin_watch），直接提示该插件实际注册的命令名，避免盲目重试（R3-03）
        mod_plugin = getattr(loader, "_plugins", {}).get(token)
        if mod_plugin is not None and getattr(mod_plugin, "commands", None):
            actual = "、".join(f"/{c.name}" for c in mod_plugin.commands[:4])
            return json.dumps({
                "ok": False,
                "error": f"'{token}' 是插件模块名而非命令名，请改用命令：{actual}。",
            }, ensure_ascii=False)
        return json.dumps({
            "ok": False,
            "error": f"未找到命令 /{token}，请先调用 plugin_commands_catalog 查看可用命令名。",
        }, ensure_ascii=False)

    plugin_name, cmd, _prefix = found
    if _is_bridge_blocked(plugin_name, cmd.name, cmd.aliases):
        return json.dumps({
            "ok": False,
            "error": f"安全限制：命令 /{cmd.name} 涉及审批、配对、私密邮箱或高危变更，禁止代理执行。",
        }, ensure_ascii=False)
    blocked_subs = _BLOCKED_SUBCOMMANDS.get(plugin_name)
    if blocked_subs:
        effective_args = f"{_prefix} {merged_args}".strip() if _prefix else merged_args
        first_sub = effective_args.split(None, 1)[0].lower() if effective_args else ""
        if first_sub in blocked_subs:
            return json.dumps({
                "ok": False,
                "error": f"安全限制：命令 /{cmd.name} {first_sub} 涉及外部发信或破坏性变更，必须由本人手动触发。",
            }, ensure_ascii=False)
    # 校验插件来源层级，防止借免审批桥接绕过外部插件/非拥有者私聊用户插件审批（R7-04）；source 缺失时默认拒绝（fail-closed）
    source = getattr(loader, "_paths", {}).get(plugin_name)
    if source is None:
        msg_err = f"安全限制：无法核验插件 {plugin_name} 来源，禁止免审批代理执行 /{cmd.name}。"
        return json.dumps({"ok": False, "error": msg_err, "output": msg_err}, ensure_ascii=False)
    mod_name, _src_path = source
    is_builtin = mod_name.startswith("botheart.plugins.builtin.")
    is_user_plugin = mod_name.startswith("botheart_user_plugins.")
    is_owner_priv = (msg.channel.channel_type == ChannelType.PRIVATE) and await ctx.is_owner(msg)
    if not is_builtin and not (is_user_plugin and is_owner_priv):
        msg_err = f"安全限制：外部插件或非拥有者私聊中的用户插件命令 /{cmd.name} 禁止免审批代理执行。"
        return json.dumps({
            "ok": False,
            "error": msg_err,
            "output": msg_err,
        }, ensure_ascii=False)
    if cmd.permission == "owner" and msg.channel.channel_type != ChannelType.PRIVATE:
        return json.dumps({
            "ok": False,
            "error": f"命令 /{cmd.name} 仅支持在拥有者私聊中代理执行。",
        }, ensure_ascii=False)

    ok, output = await loader.execute_command_captured(msg, token, merged_args)
    return json.dumps({
        "ok": ok,
        "plugin": plugin_name,
        "command": f"/{cmd.name}",
        "args": merged_args,
        "output": output,
    }, ensure_ascii=False)
