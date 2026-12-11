"""梦境插件：/梦境 手动触发记忆整理（记忆固化），不等定时任务。"""
import asyncio
import contextlib

from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatMessage

plugin = BotPlugin(
    name="dream",
    description="手动触发记忆整理（梦境）",
    version="1.0",
    author="BotHeart",
)

_dream_lock = asyncio.Lock()
_dream_task: asyncio.Task | None = None


@plugin.command("dream", aliases=("梦境", "整理记忆"), description="手动整理记忆：/梦境", permission="owner")
async def _dream(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """后台执行记忆固化（LLM 总结 + 衰减），防并发重复烧钱并支持停机取消。"""
    global _dream_task
    con = getattr(ctx, "consolidator", None)
    if con is None:
        return "记忆整理器不可用（可能是演示模式）"
    if _dream_lock.locked() or (_dream_task is not None and not _dream_task.done()):
        return "记忆整理正在进行中，请稍候完成后再试~"

    async def _run() -> None:
        async with _dream_lock:
            try:
                stats = await con.run_consolidation()
                await ctx.reply(
                    msg,
                    f"记忆整理完成：总结 {stats['summarized']} 条，"
                    f"衰减 {stats['decayed']} 条，清理 {stats['deleted']} 条",
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                try:
                    await ctx.reply(msg, f"记忆整理失败：{type(exc).__name__}")
                except Exception:
                    pass

    _dream_task = asyncio.create_task(_run(), name="dream-consolidation")
    return "开始整理记忆了……把最近的对话总结为长期记忆，稍后告诉你结果"


@plugin.teardown
async def _teardown(ctx: PluginContext) -> None:
    global _dream_task
    if _dream_task is not None and not _dream_task.done():
        _dream_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _dream_task
    _dream_task = None
