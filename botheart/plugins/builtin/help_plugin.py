"""帮助插件：只展示当前会话可用的常用命令，不改变命令执行权限。"""
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChannelType, ChatMessage

plugin = BotPlugin(
    name="help",
    description="查看常用命令",
    version="1.0",
    author="BotHeart",
)

# 展示范围与插件注册分离，后台/管理类命令仍由原分发器处理。
_COMMON_COMMANDS = (
    "help", "任务", "任务板", "认领", "完成", "放弃", "任务状态", "任务详情",
    "生活", "邮箱", "ysu", "douyin", "anyrouter", "github", "dream", "审批",
    "加入开发部", "关联身份", "配对手机", "whoami", "calc", "roll", "time", "note", "notes", "记住", "忘了",
)
_OWNER_PRIVATE_DISPLAY_COMMANDS = frozenset({"邮箱"})


@plugin.command("help", aliases=("帮助", "菜单"), description="查看常用命令：/help")
async def _help(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """按固定顺序列出当前会话获准使用的常用命令。"""
    available = {cmd.name: cmd for cmd in ctx.commands}
    is_owner = await ctx.is_owner(msg)
    is_private = msg.channel.channel_type == ChannelType.PRIVATE
    lines = ["常用命令："]
    for name in _COMMON_COMMANDS:
        cmd = available.get(name)
        if cmd is not None:
            if cmd.permission == "owner" and not is_owner:
                continue
            if cmd.name in _OWNER_PRIVATE_DISPLAY_COMMANDS and not (is_owner and is_private):
                continue
            lines.append(f"/{cmd.name} - {cmd.description or '暂无描述'}")
    return "\n".join(lines) if len(lines) > 1 else "当前会话暂无可用的常用命令。"
