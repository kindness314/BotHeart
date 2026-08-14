"""梦境插件：/梦境 手动触发记忆整理（记忆固化），不等定时任务。"""
import asyncio

from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatMessage

plugin = BotPlugin(
    name="dream",
    description="手动触发记忆整理（梦境）",
    version="1.0",
    author="BotHeart",
)


@plugin.command("dream", aliases=("梦境", "整理记忆"), description="手动整理记忆：/梦境", permission="owner")
async def _dream(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """后台执行记忆固化（LLM 总结 + 衰减），立即返回提示。"""
    con = getattr(ctx, "consolidator", None)
    if con is None:
        return "记忆整理器不可用（可能是演示模式）"

    async def _run() -> None:
        try:
            stats = await con.run_consolidation()
            await ctx.reply(
                msg,
                f"记忆整理完成：总结 {stats['summarized']} 条，"
                f"衰减 {stats['decayed']} 条，清理 {stats['deleted']} 条",
            )
        except Exception as exc:
            try:
                await ctx.reply(msg, f"记忆整理失败：{exc}")
            except Exception:
                pass

    asyncio.create_task(_run())
    return "开始整理记忆了……把最近的对话总结为长期记忆，稍后告诉你结果"
