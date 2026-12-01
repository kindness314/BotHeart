"""便签插件：/note 保存便签（CORE 记忆），/notes 列出该人的便签。"""
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.memory import MemoryKind
from botheart.schemas.message import ChannelType, ChatMessage

plugin = BotPlugin(
    name="notes",
    description="便签：记下重要的事情",
    version="1.0",
    author="BotHeart",
)

# 列表条数上限，避免刷屏
_MAX_NOTES = 20


@plugin.command("note", aliases=("记一下",), description="保存便签：/note <内容>")
async def _note(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """把内容保存为说话人的 CORE 记忆并回执。"""
    content = args.strip()
    if not content:
        return "想记点什么呢？格式：/note <内容>"
    person_id = await ctx.person_id_of(msg) if ctx.person_id_of else msg.sender_id
    await ctx.memory_add(
        person_id=person_id, content=content, kind="core",
        source_channel=msg.channel.key(),
    )
    return f"记好啦：{content}"


@plugin.command("notes", aliases=("便签",), description="列出我的便签：/notes")
async def _notes(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """列出该说话人的 CORE 记忆（按创建时间倒序）。"""
    if ctx.memory_store is None:
        return "记忆服务还没准备好，稍后再试吧~"
    person_id = await ctx.person_id_of(msg) if ctx.person_id_of else msg.sender_id
    is_group = msg.channel.channel_type == ChannelType.GROUP
    entries = await ctx.memory_store.query(
        person_id=person_id, kind=MemoryKind.CORE, limit=_MAX_NOTES,
        source_channel=msg.channel.key() if is_group else None,
        include_global=not is_group and await ctx.is_owner(msg),
    )
    if not entries:
        return "你还没有便签，用 /note <内容> 记一条吧~"
    lines = [f"{i + 1}. {e.content}" for i, e in enumerate(entries)]
    return "你的便签：\n" + "\n".join(lines)
