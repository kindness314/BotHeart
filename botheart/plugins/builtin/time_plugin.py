"""时间插件：/time 显示当前日期时间与星期。"""
from datetime import datetime

from botheart.core.clock import now_local
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatMessage

plugin = BotPlugin(
    name="time",
    description="查看当前时间",
    version="1.0",
    author="BotHeart",
)

# 中文星期映射：datetime.weekday() 返回 0 代表周一
_WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


def _format_now(now: datetime) -> str:
    """把时间格式化为「日期时间 + 星期」的中文文案。"""
    date_str = now.strftime("%Y-%m-%d %H:%M:%S")
    weekday = _WEEKDAYS[now.weekday()]
    return f"现在是 {date_str}，星期{weekday}"


# 命令处理函数：返回的字符串由 loader 发送给用户
@plugin.command("time", aliases=("现在几点", "几点啦"), description="当前时间：/time")
async def _time(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """返回当前配置时区的日期时间与星期几。"""
    return _format_now(now_local())
