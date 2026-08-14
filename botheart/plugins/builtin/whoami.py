"""身份查询插件：/whoami 查看调用者的平台身份与人物信息。"""
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatMessage

plugin = BotPlugin(
    name="whoami",
    description="查看自己的身份信息",
    version="1.0",
    author="BotHeart",
)


@plugin.command("whoami", aliases=("我是谁",), description="查看自己的身份信息：/whoami")
async def _whoami(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """返回调用者的平台身份、权限等级与绑定人物。"""
    lines = [
        f"平台：{msg.platform.value}",
        f"平台 ID：{msg.sender_id}",
        f"昵称：{msg.sender_name}",
    ]
    try:
        is_owner = await ctx.is_owner(msg)
    except Exception:
        is_owner = False
    lines.append("身份：主人" if is_owner else "身份：普通成员")
    try:
        row = await ctx.db.query_one(
            "SELECT person_id FROM bindings WHERE platform=? AND external_id=?",
            (msg.platform.value, msg.sender_id),
        )
        if row:
            person = await ctx.db.query_one(
                "SELECT name FROM persons WHERE id=?", (row["person_id"],)
            )
            if person:
                lines.append(f"人物：{person['name']}")
    except Exception:
        pass
    return "\n".join(lines)
