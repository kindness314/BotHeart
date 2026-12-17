"""自主阅读插件：薄适配层，核心动作实现已下沉至 botheart.agent.reading.actions。"""
from __future__ import annotations

import json

from botheart.agent.reading.actions import (
    discussion_owner_id as _discussion_owner_id,
    ensure_discussion_table as _ensure_discussion_table,
    load_reading_material as _material,
    run_reading_action as _run_reading_action,
)
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChannelType, ChatMessage

plugin = BotPlugin(name="autonomous_reading", description="从书目选择材料，阅读、记录回应并与拥有者共读思辨")


@plugin.setup
async def _setup(ctx: PluginContext) -> None:
    await _ensure_discussion_table(getattr(ctx, "db", None))


@plugin.tool(
    "autonomous_reading",
    description=("浏览书目，阅读材料并保存回应；也支持 share_card 提取共读思辨卡片发起讨论，"
                 "以及 discuss 把拥有者在共读中的观点与共识/分歧沉淀下来。不会自动修改人格。"),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["catalog", "read", "reflect", "reflections", "share_card", "discuss"],
                       "description": "catalog 浏览书目；read 读材料；reflect 读并写回应；reflections 查往期回应；share_card 取一张共读讨论卡；discuss 沉淀共读双方观点"},
            "work_id": {"type": "string", "description": "书目中的作品 ID"},
            "source": {"type": "string", "enum": ["local", "archive", "viewpoints"],
                       "description": "local 用户材料；archive 既有文本归档；viewpoints 数据库抽取观点"},
            "offset": {"type": "integer", "minimum": 0, "description": "材料序号，从 0 开始"},
            "question": {"type": "string", "description": "reflect 问题 / reflections 或 share_card 搜索主题 / discuss 主题"},
            "reflection_id": {"type": "string", "description": "discuss 时关联的阅读回应 ID（可选）"},
            "owner_view": {"type": "string", "description": "discuss 时拥有者表达的观点或反驳"},
            "synthesis": {"type": "string", "description": "discuss 时双方形成的共识、新问题或保留的分歧"},
        },
        "required": ["action"],
    },
)
async def _autonomous_reading(
    ctx: PluginContext, action: str = "", work_id: str = "", source: str = "",
    offset: int = 0, question: str = "", reflection_id: str = "", owner_view: str = "", synthesis: str = "",
) -> str:
    return await _run_reading_action(
        ctx, action=action, work_id=work_id, source=source,
        offset=offset, question=question, reflection_id=reflection_id,
        owner_view=owner_view, synthesis=synthesis, trusted_internal=False,
    )


@plugin.command("coread", aliases=("共读",), description="抽取一张心最近的共读思辨卡片，开启读书讨论", permission="owner")
async def _cmd_coread(ctx: PluginContext, msg: ChatMessage, args: str) -> str | None:
    if msg.channel.channel_type != ChannelType.PRIVATE or not await ctx.is_owner(msg):
        return None
    raw = json.loads(await _run_reading_action(ctx, action="share_card", question=(args or "").strip(), trusted_internal=True))
    if "error" in raw:
        return raw["error"]
    card = raw["card"]
    lines = [
        f"📖 共读思辨 · 《{card['topic']}》",
        f"问题：{card['prompt_question']}" if card.get("prompt_question") else "",
        f"心的想法：{card['heart_thought']}",
    ]
    prev = card.get("previous_discussions") or []
    if prev:
        lines.append(f"上次共读笔记：{prev[0]['owner_view']}" + (f" → {prev[0]['synthesis']}" if prev[0].get("synthesis") else ""))
    lines.append("你怎么看这段？直接回复聊就行。")
    return "\n".join(line for line in lines if line)
