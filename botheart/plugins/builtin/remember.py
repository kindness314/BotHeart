"""记忆插件：/记住 <内容> 写入 CORE 记忆，/忘了 <内容> 删除匹配的记忆。"""
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.memory import MemoryKind
from botheart.schemas.message import ChatMessage

plugin = BotPlugin(
    name="remember",
    description="记住 / 忘记事情",
    version="1.0",
    author="BotHeart",
)

# 搜索上限：忘记时最多扫描的记忆条数
_MAX_SCAN = 100


@plugin.command("记住", aliases=("记得",), description="记住一件事：/记住 <内容>")
async def _remember(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """把内容写入说话人的 CORE 记忆并回执。"""
    content = args.strip()
    if not content:
        return "想让我记住什么呢？格式：/记住 <内容>"
    person_id = await ctx.person_id_of(msg) if ctx.person_id_of else msg.sender_id
    await ctx.memory_add(person_id=person_id, content=content, kind="core")
    return f"好，我记住了：{content}"


@plugin.command("忘了", aliases=("忘记",), description="忘记一件事：/忘了 <内容>")
async def _forget(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """删除包含关键词的 CORE 记忆；无匹配则提示。"""
    content = args.strip()
    if not content:
        return "想忘记什么呢？格式：/忘了 <内容>"
    if ctx.memory_store is None:
        return "记忆服务还没准备好，稍后再试吧~"
    person_id = await ctx.person_id_of(msg) if ctx.person_id_of else msg.sender_id
    entries = await ctx.memory_store.query(
        person_id=person_id, kind=MemoryKind.CORE, limit=_MAX_SCAN
    )
    matched = [e for e in entries if content in e.content]
    if not matched:
        return "没找到相关的记忆，可能我本来就不记得这件事~"
    for entry in matched:
        await ctx.memory_store.delete(entry.id)
    return f"好啦，忘记了 {len(matched)} 条：{content}"
