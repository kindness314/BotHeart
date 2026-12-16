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

# 幂运算保护：指数上限，避免 9**9**9 这类天文数字耗尽 CPU/内存
_POW_EXP_MAX = 100
# 结果值上限：超过则拒绝（防大整数运算卡死）
_RESULT_MAX = 10**12

plugin = BotPlugin(
    name="calc",
    description="安全计算器",
    version="1.0",
    author="BotHeart",
)


def _eval_node(node: ast.AST) -> float:
    """递归求值表达式树，未知节点抛 ValueError。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        left = _eval_node(node.left)
        right = _eval_node(node.right)
        if type(node.op) is ast.Pow and (right > _POW_EXP_MAX or abs(left) > _RESULT_MAX):
            raise ValueError("幂运算指数过大")
        result = _BIN_OPS[type(node.op)](left, right)
        if isinstance(result, complex) or not isinstance(result, (int, float)):
            raise ValueError("结果超出实数计算范围")
        if abs(result) > _RESULT_MAX:
            raise ValueError("结果超出可计算范围")
        return result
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
    return _safe_eval(expr)


_MAX_EXPR_CHARS = 256


def _safe_eval(expr: str) -> str:
    """安全求值入口：命令与 LLM 工具共用。表达式非法时返回人话提示。"""
    if len(expr) > _MAX_EXPR_CHARS:
        return "这个表达式太长了，拆短一点再算吧~"
    try:
        tree = ast.parse(expr, mode="eval")
        # 白名单校验：任何函数调用/属性访问/变量名都会被拒绝
        for node in ast.walk(tree):
            if type(node) not in _ALLOWED_NODES:
                return "只支持数字和基本运算符哦~"
        result = _eval_node(tree.body)
    except (SyntaxError, ValueError, ZeroDivisionError, OverflowError, TypeError, RecursionError):
        return "这个表达式我没法算，换个试试吧~"
    if isinstance(result, float) and result.is_integer():
        result = int(result)
    return f"{expr} = {result}"


@plugin.tool(
    "calculate",
    description=(
        "精确计算数学表达式。用户问到具体数值计算（乘除、百分比、汇率换算等）"
        "或需要校验心算结果时使用，不要自己估算。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "expression": {
                "type": "string",
                "description": "算术表达式，支持 + - * / // % ** 与括号，如 (3+5)*8/2",
            }
        },
        "required": ["expression"],
    },
)
async def _calculate_tool(ctx: PluginContext, expression: str = "") -> str:
    """LLM 可调用的计算器工具。"""
    expr = (expression or "").strip()
    if not expr:
        return "缺少表达式"
    return _safe_eval(expr)
