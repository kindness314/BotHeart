"""记忆插件：/记住 <内容> 写入 CORE 记忆，/忘了 <内容> 删除匹配的记忆。"""
import json
import time

from botheart.config import settings
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.memory import MemoryKind
from botheart.schemas.message import ChannelType, ChatMessage

plugin = BotPlugin(
    name="remember",
    description="记住 / 忘记事情",
    version="1.0",
    author="BotHeart",
)

# 搜索上限：忘记时扫描足够覆盖全量核心记忆配额
_MAX_SCAN = 1200


@plugin.command("记住", aliases=("记得",), description="记住一件事：/记住 <内容>")
async def _remember(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """把内容写入说话人的 CORE 记忆并回执（受长度与容量上限约束）。"""
    content = args.strip()
    if not content:
        return "想让我记住什么呢？格式：/记住 <内容>"
    if ctx.memory_store is None:
        return "记忆服务还没准备好，稍后再试吧~"
    max_chars = max(50, int(settings.memory_content_max_chars))
    if len(content) > max_chars:
        return f"内容太长了（最多 {max_chars} 字），精简一下再让我记住吧~"
    person_id = await ctx.person_id_of(msg) if ctx.person_id_of else msg.sender_id
    is_owner = await ctx.is_owner(msg)
    quota = max(settings.memory_core_max * 5, 200) if is_owner else max(settings.memory_core_max, 20)
    existing = await ctx.memory_store.query(
        person_id=person_id, kind=MemoryKind.CORE, limit=quota + 1, include_global=False,
    )
    if len(existing) >= quota:
        return f"你的核心记忆已达到上限（{quota} 条），请先用 /忘了 清理一些旧记忆~"
    ok = await ctx.memory_add(
        person_id=person_id, content=content, kind="core",
        source_channel=msg.channel.key(),
        source_message_id=msg.id,
        source_type="manual",
    )
    if not ok:
        return "写入记忆失败了，稍后再试吧~"
    return f"好，我记住了：{content}"


@plugin.command("忘了", aliases=("忘记",), description="忘记一件事：/忘了 <内容>")
async def _forget(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """删除包含关键词的 CORE 记忆；无匹配则提示。"""
    content = args.strip()
    if len(content) < 2:
        return "请输入至少两个字符的关键词：/忘了 <内容>"
    if ctx.memory_store is None:
        return "记忆服务还没准备好，稍后再试吧~"
    person_id = await ctx.person_id_of(msg) if ctx.person_id_of else msg.sender_id
    is_private = msg.channel.channel_type == ChannelType.PRIVATE
    owner_private = is_private and await ctx.is_owner(msg)
    pending_key = f"forget_preview:{msg.channel.key()}:{person_id}"
    if content == "确认" and owner_private:
        if ctx.db is None:
            return "存储服务尚未就绪，稍后再试吧~"
        async with ctx.db.transaction():
            pending = json.loads(await ctx.db.kv_get(pending_key) or '{}')
            await ctx.db.kv_set(pending_key, '{}')
        if pending.get('expires', 0) < time.time():
            return "没有待确认的遗忘操作，请重新输入关键词。"
        matched = []
        for entry_id in pending['ids']:
            entry = await ctx.memory_store.get(entry_id)
            if entry and entry.kind == MemoryKind.CORE and entry.status == 'active' and entry.person_id in (person_id, 'global'):
                matched.append(entry)
    else:
        entries = await ctx.memory_store.query(
            person_id=person_id, kind=MemoryKind.CORE, limit=_MAX_SCAN,
            source_channel=None if is_private else msg.channel.key(), include_global=owner_private,
        )
        matched = [entry for entry in entries if content in entry.content]
        if len(matched) > 5:
            return "匹配超过五条，请提供更精确的关键词。"
        if any(entry.person_id == 'global' for entry in matched):
            if ctx.db is None:
                return "存储服务尚未就绪，稍后再试吧~"
            await ctx.db.kv_set(pending_key, json.dumps({
                'ids': [entry.id for entry in matched], 'expires': time.time() + 120,
            }))
            lines = [f"{i}. {entry.content[:120]}" for i, entry in enumerate(matched, 1)]
            return "请核对将要删除的记忆，若正确请在两分钟内回复 /忘了 确认。\n" + "\n".join(lines)
    if not matched:
        return "没找到相关的记忆，可能我本来就不记得这件事~"
    for entry in matched:
        await ctx.memory_store.delete(entry.id)
    return f"好啦，忘记了 {len(matched)} 条。"
