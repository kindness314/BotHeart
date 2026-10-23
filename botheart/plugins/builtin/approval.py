"""敏感操作审批命令：/允许 <id>、/拒绝 <id>（仅拥有者、仅私聊生效）。"""
from __future__ import annotations

from botheart.plugins.base import BotPlugin
from botheart.schemas.message import ChannelType

plugin = BotPlugin(
    name="approval",
    description="敏感操作审批",
    version="1.0",
    author="BotHeart",
)


@plugin.command("允许", aliases=("approve",), description="批准一个待审批操作", permission="owner")
async def allow(ctx, msg, args: str) -> str:
    if msg.channel.channel_type != ChannelType.PRIVATE:
        return "审批操作请在私聊里进行哦"
    aid = args.strip()
    if not aid:
        return "用法：/允许 <审批号>（如 /允许 ap_xxxx）"
    ok = await ctx.approval.decide(aid, "approve", msg.sender_name or msg.sender_id)
    return f"已批准 {aid}" if ok else f"审批单 {aid} 不存在或已处理"


@plugin.command("拒绝", aliases=("reject",), description="拒绝一个待审批操作", permission="owner")
async def reject(ctx, msg, args: str) -> str:
    if msg.channel.channel_type != ChannelType.PRIVATE:
        return "审批操作请在私聊里进行哦"
    aid = args.strip()
    if not aid:
        return "用法：/拒绝 <审批号>"
    ok = await ctx.approval.decide(aid, "reject", msg.sender_name or msg.sender_id)
    return f"已拒绝 {aid}" if ok else f"审批单 {aid} 不存在或已处理"


@plugin.command("审批", aliases=("pending",), description="查看待审批列表", permission="owner")
async def pending(ctx, msg, args: str) -> str:
    items = await ctx.approval.list(status="pending", limit=10)
    if not items:
        return "目前没有待审批的操作"
    lines = ["待审批列表："]
    for it in items:
        import json as _j
        import time as _t

        when = _t.strftime("%m-%d %H:%M", _t.localtime(it["created_at"]))
        lines.append(f"{it['id']} [{it['tool_name']}] {when} 来自 {it['requester_name']}")
        # 盲批防线:批准前必须能看到将执行的参数(截断 300 字,完整见面板)
        args_text = _j.dumps(it.get("args") or {}, ensure_ascii=False)
        lines.append(f"  参数: {args_text[:300]}{'…(截断)' if len(args_text) > 300 else ''}")
    return "\n".join(lines)
