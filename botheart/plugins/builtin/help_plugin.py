"""帮助插件：/help 列出所有可用命令（来自 loader 注入的 ctx.commands）。"""
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatMessage

plugin = BotPlugin(
    name="help",
    description="查看所有可用命令",
    version="1.0",
    author="BotHeart",
)

# 兜底帮助：拿不到命令列表时显示的固定内容
_FALLBACK_HELP = (
    "可用命令：\n"
    "/help - 查看帮助\n"
    "/roll [n] - 掷骰子\n"
    "/time - 当前时间\n"
    "/note <内容> - 保存便签\n"
    "/notes - 列出便签\n"
    "/记住 <内容> - 记住一件事\n"
    "/忘了 <内容> - 忘记一件事\n"
    "/calc <表达式> - 计算"
)


@plugin.command("help", aliases=("帮助", "菜单"), description="查看所有可用命令：/help")
async def _help(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """列出 loader 中的全部命令名与描述。"""
    commands = getattr(ctx, "commands", None) or []
    if not commands:
        return _FALLBACK_HELP
    lines = ["可用命令："]
    for cmd in commands:
        alias_text = f"（{'/'.join(cmd.aliases)}）" if cmd.aliases else ""
        desc = cmd.description or "暂无描述"
        lines.append(f"/{cmd.name}{alias_text} - {desc}")
    return "\n".join(lines)
