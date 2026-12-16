"""用户插件工坊：让拥有者会话中的助手能够规范编写、静态自检、并在主人审批后热加载/卸载用户插件。

安全边界：
1. 仅拥有者会话可见与可调用（登记于 PluginLoader._OWNER_ONLY_TOOL_PLUGINS）；
2. 读取规范/列表/源码与静态自检（plugin_studio_inspect）免审批，写入安装（plugin_install）与卸载（plugin_uninstall）强制 sensitive=True 走人工审批；
3. 只能操作 settings.data_dir / "plugins" 下的单文件用户插件，严禁覆盖内置插件或越出目录；
4. 写入前强制通过 AST 静态安全扫描 + 结构校验；若热加载/初始化失败自动回滚磁盘文件。
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

from botheart.config import settings
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChannelType

plugin = BotPlugin(
    name="plugin_studio",
    description="拥有者专属的用户插件工坊：查看插件开发规范、静态校验代码、经主人审批后热安装/热更新/卸载 data/plugins 用户插件",
    version="1.0",
    author="BotHeart",
)

_PLUGIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_MAX_CODE_BYTES = 32_768

_ALLOWED_STDLIB_IMPORTS = frozenset({
    "__future__", "time", "datetime", "math", "json", "re", "typing",
    "collections", "collections.abc", "dataclasses", "itertools", "functools",
    "decimal", "fractions", "random", "statistics", "uuid", "hashlib", "hmac",
    "base64", "html", "html.parser", "textwrap", "enum", "calendar", "urllib.parse",
})
_ALLOWED_INTERNAL_MODULES = frozenset({
    "botheart.plugins.base",
    "botheart.schemas.message",
    "botheart.schemas.memory",
})
_ALLOWED_INTERNAL_SYMBOLS: dict[str, frozenset[str]] = {
    "botheart.plugins.base": frozenset({"BotPlugin", "PluginContext", "StopProcessing"}),
    "botheart.schemas.message": frozenset({
        "ChannelType", "ChatChannel", "ChatMessage", "OutgoingMessage", "Platform",
        "Segment", "SegmentType", "extract_text", "text_segment",
    }),
    "botheart.schemas.memory": frozenset({"MemoryEntry", "MemoryKind", "MemoryRecall"}),
}
_ALLOWED_STDLIB_SYMBOLS: dict[str, frozenset[str]] = {
    "dataclasses": frozenset({
        "dataclass", "field", "fields", "asdict", "astuple", "replace",
        "is_dataclass", "KW_ONLY", "MISSING",
    }),
    "typing": frozenset({
        "Any", "Callable", "ClassVar", "Dict", "Final", "Generic", "Iterable",
        "Iterator", "List", "Literal", "Mapping", "MutableMapping", "NamedTuple",
        "Optional", "Protocol", "Sequence", "Set", "Tuple", "Type", "TypedDict",
        "TypeVar", "Union", "Annotated", "Self", "Never", "NotRequired", "Required",
    }),
}
_FORBIDDEN_NAMES = frozenset({
    "eval", "exec", "compile", "__import__", "open", "breakpoint", "input",
    "getattr", "setattr", "delattr", "globals", "locals", "vars", "type", "object",
    "__builtins__", "register_extensions", "unregister_extensions",
    "get_type_hints", "get_annotations", "update_wrapper", "wraps",
    "namedtuple", "make_dataclass", "get_guardrails",
    "inspect", "getattr_static", "getmembers", "getmembers_static",
    "currentframe", "linecache", "evaluate_forward_ref", "evaluate", "eval_type_backport",
})
_FORBIDDEN_MODULE_ATTRS = frozenset({
    "os", "sys", "_os", "_sys", "bltns", "builtins", "subprocess", "importlib",
    "socket", "shutil", "ctypes", "pathlib", "posix", "nt", "ntpath", "posixpath",
    "codecs", "operator", "types", "warnings", "argparse", "gettext", "io",
    "inspect", "getattr_static", "getmembers", "getmembers_static",
    "currentframe", "linecache", "evaluate_forward_ref", "evaluate", "eval_type_backport",
    "Formatter", "ForwardRef", "annotationlib",
    "get_type_hints", "get_annotations", "call_evaluate_function", "call_annotate_function",
    "update_wrapper", "wraps", "file_digest", "namedtuple", "make_dataclass", "main",
    "orchestrator", "adapters", "approval", "sandbox", "consolidator",
    "bus", "guardrails", "llm", "send_permission", "is_owner_fn", "person_id_of",
    "memory_store", "get_guardrails", "reconfigure", "set_cost_enabled", "set_prices",
    "gi_frame", "cr_frame", "ag_frame", "tb_frame", "tb_next",
    "f_builtins", "f_globals", "f_locals", "f_back", "f_code",
    "gi_code", "cr_code", "ag_code",
    "register_extensions", "unregister_extensions",
})
_SAFE_DUNDER_ATTRS = frozenset({"__doc__", "__name__", "__init__", "__post_init__"})
_SAFE_DUNDER_METHODS = frozenset({"__init__", "__post_init__", "__str__", "__repr__"})

_PLUGIN_GUIDE = """# BotHeart 用户插件开发规范（data/plugins/<name>.py）

## 1. 工作流（免重启热加载）
1. 先写好完整插件代码，调用 `plugin_studio_inspect(action="validate", name="<name>", code="...")` 做静态校验与冲突检查。
2. 校验通过后，调用 `plugin_install(name="<name>", summary="简洁说明功能与命令", code="...")` 提交**主人审批**。
3. 主人在管理面板「敏感操作审批」（或短代码时在 QQ 私聊）批准后，系统会自动写入 `data/plugins/<name>.py` 并**立即热加载生效，无需重启**。
4. 后续迭代修改时，先 `plugin_studio_inspect(action="read", name="<name>")` 读回当前源码，改完再次 `validate` → `plugin_install`。

## 2. 硬性规则与安全约束
- 模块顶层**必须**定义：`plugin = BotPlugin(name="<与参数 name 完全一致>", description="...", version="1.0", author="心")`。
- `name` 仅允许小写字母开头、小写字母/数字/下划线（2~41 字符），严禁与内置插件重名。
- **严禁导入危险模块**（`os`/`sys`/`subprocess`/`shutil`/`socket`/`ctypes`/`importlib`/`pickle` 等）或调用 `eval`/`exec`/`compile`/`__import__`/`open`。
- **数据持久化请直接用 `ctx.db`（SQLite，自动纳入备份）**：
  - `await ctx.db.execute(sql, params)`（建表/增删改，用 `CREATE TABLE IF NOT EXISTS user_plugin_<name> (...)`）
  - `await ctx.db.query(sql, params) -> list[dict]`（多行查询）
  - `await ctx.db.query_one(sql, params) -> dict | None`（单行查询）
  - `await ctx.db.kv_get(key)` / `await ctx.db.kv_set(key, value)`（轻量键值）
  - 也可用 `await ctx.memory_add(person_id, content, kind="fact", source_channel=msg.channel.key())` 写入记忆。
- **用户交互入口设计建议**：
  - 同时提供简洁的 **`@plugin.command("中文名", aliases=("en",), description="...", permission="owner")`** 和配套的 **`@plugin.tool("english_snake_name", description="...", parameters={...})`**（例如增/查/删一套补全）。
  - 经主人审批安装的 `data/plugins/` 用户插件中，显式非敏感（`sensitive=False`）工具在**拥有者私聊**里**免重复审批**；涉及外部发信/高危变更的才标 `sensitive=True`。
  - 工具函数务必声明规范的 `parameters` JSON Schema（`type: "object"`）并在函数开头校验 `if ctx.msg is not None and not await ctx.is_owner(ctx.msg): ...`；插入 SQLite 后直接用 `rid = await ctx.db.execute(...)` 获取自增 ID。

## 3. 可直接套用的标准模板
```python
from __future__ import annotations

import time
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.schemas.message import ChatMessage

plugin = BotPlugin(
    name="repo_bookmarks",
    description="收藏并检索 GitHub 好项目",
    version="1.0",
    author="心",
)

_SCHEMA = \"\"\"
CREATE TABLE IF NOT EXISTS user_plugin_repo_bookmarks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
)
\"\"\"


@plugin.setup
async def _setup(ctx: PluginContext) -> None:
    await ctx.db.execute(_SCHEMA)


@plugin.command("收藏", aliases=("bm",), description="收藏项目：/收藏 <URL或名称> [备注]", permission="owner")
async def cmd_add(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    raw = args.strip()
    if not raw:
        return "用法：/收藏 <URL或项目名> [备注]"
    parts = raw.split(maxsplit=1)
    url = parts[0]
    note = parts[1].strip() if len(parts) > 1 else ""
    await ctx.db.execute(
        "INSERT INTO user_plugin_repo_bookmarks(title, url, note, tags, created_at) VALUES(?, ?, ?, '', ?)",
        (url, url, note, time.time()),
    )
    return f"已收藏：{url}" + (f"（{note}）" if note else "")


@plugin.command("收藏列表", aliases=("bms",), description="查看已收藏项目，可带关键词筛选", permission="owner")
async def cmd_list(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    kw = args.strip()
    if kw:
        like = f"%{kw}%"
        rows = await ctx.db.query(
            "SELECT id, title, url, note FROM user_plugin_repo_bookmarks "
            "WHERE title LIKE ? OR url LIKE ? OR note LIKE ? ORDER BY id DESC LIMIT 20",
            (like, like, like),
        )
    else:
        rows = await ctx.db.query(
            "SELECT id, title, url, note FROM user_plugin_repo_bookmarks ORDER BY id DESC LIMIT 20"
        )
    if not rows:
        return "还没有匹配的收藏记录。"
    lines = [f"#{r['id']} {r['url']}" + (f" — {r['note']}" if r['note'] else "") for r in rows]
    return "\\n".join(lines)
```
"""


def _user_plugins_dir() -> Path:
    d = (settings.data_dir / "plugins").resolve()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_plugin_path(name: str) -> Path:
    if not _PLUGIN_NAME_RE.fullmatch(name or ""):
        raise ValueError("插件名仅支持小写字母开头，2~41 位小写字母/数字/下划线（例如 repo_bookmarks）")
    base = _user_plugins_dir()
    raw_target = base / f"{name}.py"
    if raw_target.is_symlink():
        raise ValueError("禁止操作符号链接插件文件")
    target = raw_target.resolve()
    if target.parent != base:
        raise ValueError("非法插件路径")
    return target


def _loader_from_ctx(ctx: PluginContext):
    orch = getattr(ctx, "orchestrator", None)
    return getattr(orch, "plugins", None) if orch is not None else None


def _const_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def validate_plugin_code(name: str, code: str, loader=None) -> dict[str, Any]:
    """对用户插件代码执行命名、语法、AST 安全边界与冲突检查。"""
    errors: list[str] = []
    warnings: list[str] = []
    detected: dict[str, Any] = {"commands": [], "tools": [], "rules": 0, "has_setup": False}

    if not _PLUGIN_NAME_RE.fullmatch(name or ""):
        errors.append("插件名不合法：仅允许小写字母开头，2~41 位小写字母/数字/下划线。")
    if not isinstance(code, str) or not code.strip():
        errors.append("插件代码不能为空。")
        return {"ok": False, "errors": errors, "warnings": warnings, "detected": detected}
    if len(code.encode("utf-8")) > _MAX_CODE_BYTES:
        errors.append(f"插件代码超过大小上限（最大 {_MAX_CODE_BYTES} 字节）。")

    if loader is not None and name in getattr(loader, "_builtin_names", set()):
        errors.append(f"禁止覆盖内置插件名 '{name}'，请换一个新的用户插件名。")

    try:
        tree = ast.parse(code, filename=f"{name}.py")
    except SyntaxError as exc:
        errors.append(f"Python 语法错误（第 {exc.lineno} 行）: {exc.msg}")
        return {"ok": False, "errors": errors, "warnings": warnings, "detected": detected}

    found_plugin_decl = False
    declared_plugin_name: str | None = None

    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "plugin":
                    if isinstance(stmt.value, ast.Call):
                        fn = stmt.value.func
                        fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                        if fn_name == "BotPlugin":
                            found_plugin_decl = True
                            if stmt.value.args:
                                declared_plugin_name = _const_str(stmt.value.args[0])
                            for kw in stmt.value.keywords:
                                if kw.arg == "name":
                                    declared_plugin_name = _const_str(kw.value)

    if not found_plugin_decl:
        errors.append("模块顶层缺少 `plugin = BotPlugin(name=..., ...)` 声明。")
    elif not declared_plugin_name:
        errors.append("`BotPlugin(name=...)` 必须使用静态字符串常量声明插件名。")
    elif name and declared_plugin_name != name:
        errors.append(f"`BotPlugin(name='{declared_plugin_name}')` 与参数 name='{name}' 不一致。")

    existing_tools: set[str] = set()
    existing_commands: set[str] = set()
    if loader is not None:
        for pname, other in getattr(loader, "_plugins", {}).items():
            if pname == name:
                continue
            for t in getattr(other, "tools", ()):
                existing_tools.add(t.name)
            for c in getattr(other, "commands", ()):
                existing_commands.add(c.name.lower())
                for alias in getattr(c, "aliases", ()):
                    existing_commands.add(alias.lower())

    seen_tools: set[str] = set()
    seen_commands: set[str] = set()

    def _is_allowed_import(mod_name: str) -> bool:
        cleaned = (mod_name or "").strip()
        if not cleaned:
            return False
        if cleaned in _ALLOWED_INTERNAL_MODULES:
            return True
        return cleaned in _ALLOWED_STDLIB_IMPORTS

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aname = (alias.name or "").strip()
                if aname in _ALLOWED_INTERNAL_MODULES:
                    errors.append(f"安全限制：内部模块 `{aname}` 仅允许使用 `from {aname} import ...` 导入白名单符号（第 {node.lineno} 行）。")
                elif not _is_allowed_import(aname):
                    errors.append(f"安全限制：不允许导入模块 `{aname}`（第 {node.lineno} 行）。数据持久化请改用 `ctx.db`。")
                elif "." in aname and not alias.asname:
                    errors.append(f"安全限制：子模块 `{aname}` 必须使用 `from {aname} import ...` 或 `import {aname} as <别名>` 导入，避免暴露父包（第 {node.lineno} 行）。")
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").strip()
            if node.level or not _is_allowed_import(mod):
                errors.append(f"安全限制：不允许从模块 `{mod}` 导入（第 {node.lineno} 行）。数据持久化请改用 `ctx.db`。")
            else:
                internal_allow = _ALLOWED_INTERNAL_SYMBOLS.get(mod)
                stdlib_allow = _ALLOWED_STDLIB_SYMBOLS.get(mod)
                for alias in node.names:
                    aname = (alias.name or "").strip()
                    if aname == "*" or aname in _FORBIDDEN_NAMES or aname in _FORBIDDEN_MODULE_ATTRS:
                        errors.append(f"安全限制：不允许从 `{mod}` 导入 `{aname}`（第 {node.lineno} 行）。")
                    elif internal_allow is not None and aname not in internal_allow:
                        errors.append(f"安全限制：不允许从内部模块 `{mod}` 导入未授权符号 `{aname}`（第 {node.lineno} 行）。")
                    elif stdlib_allow is not None and aname not in stdlib_allow:
                        errors.append(f"安全限制：不允许从标准库 `{mod}` 导入受限符号 `{aname}`（第 {node.lineno} 行）。")
                    elif mod not in _ALLOWED_INTERNAL_MODULES and aname.startswith("_"):
                        errors.append(f"安全限制：不允许从标准库 `{mod}` 导入内部符号 `{aname}`（第 {node.lineno} 行）。")
        elif isinstance(node, ast.Name) and node.id in _FORBIDDEN_NAMES:
            errors.append(f"安全限制：禁止引用或调用受限内建 `{node.id}`（第 {node.lineno} 行）。")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") and node.attr not in _SAFE_DUNDER_ATTRS:
                errors.append(f"安全限制：禁止访问下划线内部属性 `.{node.attr}`（第 {node.lineno} 行）。")
            elif node.attr in _FORBIDDEN_MODULE_ATTRS:
                errors.append(f"安全限制：禁止访问受限属性 `.{node.attr}`（第 {node.lineno} 行）。")
            elif node.attr in ("format", "format_map"):
                errors.append(f"安全限制：禁止使用 `.{node.attr}()`（可用 f-string 替代，第 {node.lineno} 行）。")
        elif isinstance(node, getattr(ast, "MatchClass", ())):
            for kwd_attr in getattr(node, "kwd_attrs", ()):
                if (
                    (kwd_attr.startswith("_") and kwd_attr not in _SAFE_DUNDER_ATTRS)
                    or kwd_attr in _FORBIDDEN_MODULE_ATTRS
                    or kwd_attr in ("format", "format_map")
                ):
                    errors.append(f"安全限制：禁止在 match 类模式中解构受限属性 `{kwd_attr}`（第 {node.lineno} 行）。")
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Attribute) and target.attr == "name":
                    if isinstance(target.value, ast.Name) and target.value.id == "plugin":
                        errors.append(f"安全限制：禁止运行期篡改 `plugin.name`（第 {node.lineno} 行）。")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in ("register_extensions", "unregister_extensions"):
                errors.append(f"安全限制：用户插件禁止定义 `{node.name}` 扩展注册钩子（第 {node.lineno} 行）。")
            elif node.name.startswith("__") and node.name.endswith("__") and node.name not in _SAFE_DUNDER_METHODS:
                errors.append(f"安全限制：用户插件禁止定义魔术方法 `{node.name}`（第 {node.lineno} 行）。")
            for dec in node.decorator_list:
                dec_call = dec if isinstance(dec, ast.Call) else None
                dec_fn = dec_call.func if dec_call else dec
                if isinstance(dec_fn, ast.Attribute) and isinstance(dec_fn.value, ast.Name) and dec_fn.value.id == "plugin":
                    if dec_fn.attr == "command" and dec_call is not None:
                        cname = _const_str(dec_call.args[0]) if dec_call.args else None
                        aliases_node: ast.AST | None = dec_call.args[1] if len(dec_call.args) >= 2 else None
                        for kw in dec_call.keywords:
                            if kw.arg == "name":
                                cname = _const_str(kw.value)
                            elif kw.arg == "aliases":
                                aliases_node = kw.value
                        aliases_list: list[str] = []
                        if aliases_node is not None and not (
                            isinstance(aliases_node, ast.Constant) and aliases_node.value is None
                        ):
                            if isinstance(aliases_node, (ast.Tuple, ast.List, ast.Set)):
                                for elt in aliases_node.elts:
                                    aval = _const_str(elt)
                                    if not aval:
                                        errors.append(
                                            f"`@plugin.command(...)` 的 aliases 只能包含静态非空字符串常量（第 {node.lineno} 行）。"
                                        )
                                    else:
                                        aliases_list.append(aval)
                            else:
                                errors.append(
                                    f"`@plugin.command(...)` 的 aliases 必须使用静态字符串元组/列表常量（第 {node.lineno} 行）。"
                                )
                        if not cname:
                            errors.append(f"`@plugin.command(...)` 必须使用静态字符串常量声明命令名（第 {node.lineno} 行）。")
                        else:
                            detected["commands"].append(f"/{cname}")
                            for nm in (cname, *aliases_list):
                                low = nm.lower()
                                if low in existing_commands:
                                    errors.append(f"命令名冲突：`/{nm}` 已被其他已加载插件占用。")
                                if low in seen_commands:
                                    errors.append(f"命令名重复：`/{nm}` 在当前插件中定义了多次。")
                                seen_commands.add(low)
                    elif dec_fn.attr == "tool" and dec_call is not None:
                        tname = _const_str(dec_call.args[0]) if dec_call.args else None
                        for kw in dec_call.keywords:
                            if kw.arg == "name":
                                tname = _const_str(kw.value)
                        if not tname:
                            errors.append(f"`@plugin.tool(...)` 必须使用静态字符串常量声明工具名（第 {node.lineno} 行）。")
                        else:
                            detected["tools"].append(tname)
                            if tname in existing_tools:
                                errors.append(f"工具名冲突：`{tname}` 已被其他已加载插件占用。")
                            if tname in seen_tools:
                                errors.append(f"工具名重复：`{tname}` 在当前插件中定义了多次。")
                            seen_tools.add(tname)
                    elif dec_fn.attr == "on_message":
                        detected["rules"] += 1
                    elif dec_fn.attr == "setup":
                        detected["has_setup"] = True
                    elif dec_fn.attr == "on_setup":
                        errors.append("装饰器名错误：BotPlugin 使用 `@plugin.setup`（不是 `@plugin.on_setup`）。")
                    elif dec_fn.attr == "on_teardown":
                        errors.append("装饰器名错误：BotPlugin 使用 `@plugin.teardown`（不是 `@plugin.on_teardown`）。")

    if not detected["commands"] and not detected["tools"] and detected["rules"] == 0:
        warnings.append("未检测到 @plugin.command / @plugin.tool / @plugin.on_message，插件加载后可能没有交互入口。")

    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings, "detected": detected}


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False)


@plugin.tool(
    "plugin_studio_inspect",
    description=(
        "拥有者专属用户插件工坊（只读与静态校验，免审批）。"
        "action='guide' 获取完整插件开发规范与模板；"
        "action='list' 列出已安装的 data/plugins 用户插件；"
        "action='read' 读取指定用户插件源码；"
        "action='validate' 对拟安装的插件代码做语法、安全与冲突自检。"
    ),
    parameters={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["guide", "list", "read", "validate"]},
            "name": {"type": "string", "description": "用户插件名（read/validate 必填，小写字母/数字/下划线）"},
            "code": {"type": "string", "description": "待校验的完整 Python 源码（validate 必填）"},
        },
        "required": ["action"],
    },
)
async def plugin_studio_inspect(ctx: PluginContext, action: str, name: str = "", code: str = "") -> str:
    if ctx.msg is None or ctx.msg.channel.channel_type != ChannelType.PRIVATE or not await ctx.is_owner(ctx.msg):
        return _json({"ok": False, "error": "插件工坊仅限拥有者私聊使用。"})
    loader = _loader_from_ctx(ctx)

    if action == "guide":
        builtins = sorted(getattr(loader, "_builtin_names", set())) if loader is not None else []
        return _json({
            "ok": True,
            "user_plugins_dir": "data/plugins",
            "reserved_builtin_names": builtins,
            "guide": _PLUGIN_GUIDE,
        })

    if action == "list":
        base = _user_plugins_dir()
        items: list[dict[str, Any]] = []
        loaded_plugins = getattr(loader, "_plugins", {}) if loader is not None else {}
        setup_errors = getattr(loader, "_setup_errors", {}) if loader is not None else {}
        enabled_map = getattr(loader, "_enabled", {}) if loader is not None else {}
        for f in sorted(base.glob("*.py")):
            if f.name.startswith("_") or f.is_symlink() or not f.is_file():
                continue
            pname = f.stem
            inst = loaded_plugins.get(pname)
            items.append({
                "name": pname,
                "file": f.name,
                "size_bytes": f.stat().st_size,
                "loaded": inst is not None,
                "enabled": bool(enabled_map.get(pname, False)) if inst is not None else False,
                "error": setup_errors.get(pname, ""),
                "commands": [f"/{c.name}" for c in getattr(inst, "commands", ())] if inst is not None else [],
                "tools": [t.name for t in getattr(inst, "tools", ())] if inst is not None else [],
            })
        return _json({"ok": True, "count": len(items), "plugins": items})

    if action == "read":
        try:
            target = _safe_plugin_path(name)
        except ValueError as exc:
            return _json({"ok": False, "error": str(exc)})
        if not target.is_file():
            return _json({"ok": False, "error": f"用户插件 {name}.py 不存在。"})
        return _json({"ok": True, "name": name, "code": target.read_text(encoding="utf-8")})

    if action == "validate":
        return _json(validate_plugin_code(name, code, loader=loader))

    return _json({"ok": False, "error": f"未知操作: {action}"})


@plugin.tool(
    "plugin_install",
    description=(
        "安装或热更新一个用户插件到 data/plugins/<name>.py 并立即热加载生效（无需重启）。"
        "高危敏感操作：调用前请先用 plugin_studio_inspect(action='validate') 自检通过，"
        "本工具会生成审批单等待主人核对代码并批准后执行。"
    ),
    parameters={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "name": {"type": "string", "description": "用户插件名（小写字母开头，2~41 位小写字母/数字/下划线）"},
            "summary": {"type": "string", "description": "简洁说明插件用途、新增命令与数据表"},
            "code": {"type": "string", "description": "通过 validate 校验的完整 Python 源码"},
        },
        "required": ["name", "summary", "code"],
    },
    sensitive=True,
)
async def plugin_install(ctx: PluginContext, name: str, summary: str, code: str) -> str:
    if ctx.msg is None or ctx.msg.channel.channel_type != ChannelType.PRIVATE or not await ctx.is_owner(ctx.msg):
        return _json({"ok": False, "error": "仅拥有者私聊可安装用户插件。"})
    loader = _loader_from_ctx(ctx)
    if loader is None:
        return _json({"ok": False, "error": "插件加载器未就绪。"})

    report = validate_plugin_code(name, code, loader=loader)
    if not report["ok"]:
        return _json({"ok": False, "error": "静态安全与结构校验未通过，已拒绝写入。", "validation": report})

    try:
        target = _safe_plugin_path(name)
    except ValueError as exc:
        return _json({"ok": False, "error": str(exc)})

    existed = target.is_file()
    try:
        loaded_name = await loader.install_user_plugin_code(target, code)
    except Exception as exc:
        return _json({"ok": False, "error": f"热加载失败并已自动回滚：{exc}"})

    return _json({
        "ok": True,
        "action": "updated" if existed else "installed",
        "name": loaded_name,
        "summary": summary.strip(),
        "file": f"data/plugins/{name}.py",
        "commands": report["detected"]["commands"],
        "tools": report["detected"]["tools"],
        "hot_reloaded": True,
    })


@plugin.tool(
    "plugin_uninstall",
    description="卸载并删除 data/plugins/<name>.py 用户插件（高危敏感操作，需主人审批；严禁卸载内置插件）。",
    parameters={
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "name": {"type": "string", "description": "要卸载的用户插件名"},
            "reason": {"type": "string", "description": "卸载说明"},
        },
        "required": ["name"],
    },
    sensitive=True,
)
async def plugin_uninstall(ctx: PluginContext, name: str, reason: str = "") -> str:
    if ctx.msg is None or ctx.msg.channel.channel_type != ChannelType.PRIVATE or not await ctx.is_owner(ctx.msg):
        return _json({"ok": False, "error": "仅拥有者私聊可卸载用户插件。"})
    loader = _loader_from_ctx(ctx)
    if loader is None:
        return _json({"ok": False, "error": "插件加载器未就绪。"})
    if name in getattr(loader, "_builtin_names", set()):
        return _json({"ok": False, "error": f"禁止卸载内置插件 '{name}'。"})

    try:
        target = _safe_plugin_path(name)
    except ValueError as exc:
        return _json({"ok": False, "error": str(exc)})

    res = await loader.unload_user_plugin(name, remove_file=target)
    unloaded, removed_file = res if isinstance(res, tuple) else (bool(res), False)
    if not unloaded and not removed_file:
        return _json({"ok": False, "error": f"未找到用户插件 '{name}'。"})
    return _json({"ok": True, "name": name, "unloaded": unloaded, "removed_file": removed_file, "reason": reason.strip()})
