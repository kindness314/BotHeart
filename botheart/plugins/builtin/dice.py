"""骰子插件：/roll [n] 生成 1~n 的随机数（默认 100），别名 /dice。"""
import random

from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatMessage

plugin = BotPlugin(
    name="dice",
    description="掷骰子 / 随机数",
    version="1.0",
    author="BotHeart",
)

# 上限：避免输入超大范围导致无意义的随机
_MAX_SIDES = 1_000_000


@plugin.command("roll", aliases=("dice",), description="掷骰子：/roll [n]（默认 100）")
async def _roll(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """生成 1~n 的随机数，n 默认 100，可传参数指定范围。"""
    sides = 100
    arg = args.strip().split()[0] if args.strip() else ""
    if arg:
        try:
            sides = int(arg)
        except ValueError:
            return "参数不对哦，给我一个正整数试试，比如 /roll 6"
    if sides < 1:
        return "范围至少是 1 啦~"
    if sides > _MAX_SIDES:
        sides = _MAX_SIDES
    return f"掷出了 {random.randint(1, sides)}（范围 1~{sides}）"
