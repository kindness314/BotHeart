"""计算器插件：/calc <表达式>，用 ast 安全求值（只允许数字与运算符）。"""
import ast
import operator

from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatMessage

# 允许的二元运算符
_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

# 允许的 AST 节点集合（含运算符节点本身）
_ALLOWED_NODES = {ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.UAdd, ast.USub} | set(_BIN_OPS.keys())

plugin = BotPlugin(
    name="calc",
    description="安全计算器",
    version="1.0",
    author="BotHeart",
)


def _eval_node(node: ast.AST) -> float:
    """递归求值表达式树，未知节点抛 ValueError。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        return _BIN_OPS[type(node.op)](_eval_node(node.left), _eval_node(node.right))
    if isinstance(node, ast.UnaryOp):
        value = _eval_node(node.operand)
        return -value if isinstance(node.op, ast.USub) else value
    raise ValueError("表达式包含不支持的语法")


@plugin.command("calc", aliases=("计算",), description="计算表达式：/calc 1+2*3")
async def _calc(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    """安全求值算术表达式并返回结果。"""
    expr = args.strip()
    if not expr:
        return "想算什么？格式：/calc <表达式>"
    try:
        tree = ast.parse(expr, mode="eval")
        # 白名单校验：任何函数调用/属性访问/变量名都会被拒绝
        for node in ast.walk(tree):
            if type(node) not in _ALLOWED_NODES:
                return "只支持数字和基本运算符哦~"
        result = _eval_node(tree.body)
    except (SyntaxError, ValueError, ZeroDivisionError, OverflowError, TypeError):
        return "这个表达式我没法算，换个试试吧~"
    if isinstance(result, float) and result.is_integer():
        result = int(result)
    return f"{expr} = {result}"
