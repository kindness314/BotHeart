"""插件加载器：发现、加载、热更新、消息分发与 LLM 工具桥接。

发现路径：
- botheart/plugins/builtin 包内各模块（内置插件）
- settings.data_dir/plugins/*.py（用户插件目录，首次自动创建）
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import pkgutil
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

from botheart.config import settings
from botheart.core.bus import EVENT_PLUGIN_LOADED, EVENT_PLUGIN_UNLOADED, EventBus
from botheart.logging import get_logger
from botheart.guardrails import GuardrailBlocked
from botheart.schemas.message import ChatMessage

from botheart.plugins.base import BotPlugin, Command, PluginContext, Rule, StopProcessing

log = get_logger(__name__)


class PluginLoader:
    """插件加载与消息分发。"""

    def __init__(self, db, ctx_builder: Callable[[], PluginContext]):
        self.db = db
        self.ctx_builder = ctx_builder
        self._plugins: dict[str, BotPlugin] = {}  # 插件名 -> 实例
        self._modules: dict[str, ModuleType] = {}  # 插件名 -> 模块
        self._paths: dict[str, tuple[str, Path]] = {}  # 插件名 -> (导入名, 文件路径)
        self._enabled: dict[str, bool] = {}  # 插件名 -> 是否启用（内存缓存）
        self._watch_task: asyncio.Task | None = None
        self._bus: EventBus | None = self._fetch_bus()

    def _fetch_bus(self) -> EventBus | None:
        """从 ctx_builder 构造的上下文里取出事件总线（尽力而为）。"""
        try:
            ctx = self.ctx_builder()
            return ctx.bus if ctx is not None else None
        except GuardrailBlocked:
            raise
        except Exception:
            return None

    async def _emit(self, event: str, payload: Any = None) -> None:
        """发布插件生命周期事件（总线不可用则忽略）。

        main 构造时 ctx_builder 为 None 后赋值，__init__ 阶段取不到 bus；
        这里惰性重取，保证构造时序无关。
        """
        if self._bus is None:
            self._bus = self._fetch_bus()
        if self._bus is None:
            return
        try:
            await self._bus.emit(event, payload)
        except GuardrailBlocked:
            raise
        except Exception:
            log.exception("插件事件发送失败: %s", event)

    # ---- 发现与加载 ----

    def _discover(self) -> list[tuple[str, Path]]:
        """返回 [(导入名, 文件路径)] 列表：先内置插件，后用户插件。"""
        found: list[tuple[str, Path]] = []
        # 内置插件：botheart/plugins/builtin 包内各模块
        import botheart.plugins.builtin as builtin_pkg

        pkg_dir = Path(builtin_pkg.__file__).parent
        for info in pkgutil.iter_modules(builtin_pkg.__path__):
            found.append((f"botheart.plugins.builtin.{info.name}", pkg_dir / f"{info.name}.py"))
        # 用户插件：settings.data_dir/plugins/*.py（首次自动创建目录）
        user_dir = settings.data_dir / "plugins"
        user_dir.mkdir(parents=True, exist_ok=True)
        for path in sorted(user_dir.glob("*.py")):
            found.append((f"botheart_user_plugins.{path.stem}", path))
        return found

    def _import_module(self, import_name: str, path: Path) -> ModuleType:
        """按文件路径导入模块（内置/用户插件统一处理，支持重复导入）。"""
        if import_name in sys.modules:
            del sys.modules[import_name]
        spec = importlib.util.spec_from_file_location(import_name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"无法解析模块: {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[import_name] = module
        spec.loader.exec_module(module)
        return module

    async def _load_one(self, import_name: str, path: Path) -> None:
        """导入单个模块并注册其中的 plugin 实例。"""
        try:
            module = self._import_module(import_name, path)
        except GuardrailBlocked:
            raise
        except Exception:
            log.exception("插件模块导入失败: %s", path)
            return
        plugin = getattr(module, "plugin", None)
        if not isinstance(plugin, BotPlugin):
            log.warning("跳过 %s：未找到 plugin 全局变量", path)
            return
        # 首次登记 plugin_state（默认启用）
        await self.db.execute(
            "INSERT OR IGNORE INTO plugin_state(plugin, enabled) VALUES(?, 1)",
            (plugin.name,),
        )
        enabled = await self._is_enabled(plugin.name)
        self._plugins[plugin.name] = plugin
        self._modules[plugin.name] = module
        self._paths[plugin.name] = (import_name, path)
        self._enabled[plugin.name] = enabled
        if enabled and plugin._setup is not None:
            await plugin._setup(self._build_ctx())
        await self._emit(EVENT_PLUGIN_LOADED, plugin.name)
        log.info("插件已加载: %s v%s（启用=%s）", plugin.name, plugin.version, enabled)

    async def load_all(self) -> None:
        """发现并加载所有插件（内置 + 用户目录）。"""
        for import_name, path in self._discover():
            await self._load_one(import_name, path)
        log.info("插件加载完成，共 %d 个", len(self._plugins))

    async def _is_enabled(self, name: str) -> bool:
        """读取插件启用状态；无记录视为默认启用。"""
        row = await self.db.query_one(
            "SELECT enabled FROM plugin_state WHERE plugin=?", (name,)
        )
        return bool(row["enabled"]) if row else True

    async def set_enabled(self, name: str, enabled: bool) -> None:
        """启用/禁用插件（热更新）：禁用时调 teardown，启用时调 setup。"""
        plugin = self._plugins.get(name)
        if plugin is None:
            raise KeyError(f"未知插件: {name}")
        if self._enabled.get(name, True) == enabled:
            return
        await self.db.execute(
            "INSERT INTO plugin_state(plugin, enabled) VALUES(?, ?) "
            "ON CONFLICT(plugin) DO UPDATE SET enabled=excluded.enabled",
            (name, 1 if enabled else 0),
        )
        self._enabled[name] = enabled
        ctx = self._build_ctx()
        if enabled:
            if plugin._setup is not None:
                await plugin._setup(ctx)
            await self._emit(EVENT_PLUGIN_LOADED, name)
            log.info("插件已启用: %s", name)
        else:
            if plugin._teardown is not None:
                await plugin._teardown(ctx)
            await self._emit(EVENT_PLUGIN_UNLOADED, name)
            log.info("插件已禁用: %s", name)

    async def reload(self, name: str) -> None:
        """重新加载插件（源码热更新后调用）。"""
        if name not in self._plugins:
            raise KeyError(f"未知插件: {name}")
        plugin = self._plugins[name]
        import_name, path = self._paths[name]
        if self._enabled.get(name, True) and plugin._teardown is not None:
            await plugin._teardown(self._build_ctx())
        module = self._import_module(import_name, path)
        new_plugin = getattr(module, "plugin", None)
        if not isinstance(new_plugin, BotPlugin):
            raise ValueError(f"插件 {name} 重载后缺少 plugin 全局变量")
        self._plugins[name] = new_plugin
        self._modules[name] = module
        if self._enabled.get(name, True) and new_plugin._setup is not None:
            await new_plugin._setup(self._build_ctx())
        await self._emit(EVENT_PLUGIN_LOADED, name)
        log.info("插件已重载: %s", name)

    async def watch(self) -> None:
        """监听用户插件目录，文件变更自动重载对应插件（watchfiles，可选）。"""
        if self._watch_task is not None:
            return
        try:
            from watchfiles import awatch
        except ImportError:
            log.info("watchfiles 未安装，插件目录监听未启用")
            return
        user_dir = settings.data_dir / "plugins"
        user_dir.mkdir(parents=True, exist_ok=True)

        async def _loop() -> None:
            try:
                async for changes in awatch(str(user_dir)):
                    for _change, path in changes:
                        p = Path(path)
                        if p.suffix != ".py":
                            continue
                        for name, (_import_name, mod_path) in self._paths.items():
                            if Path(mod_path) == p:
                                try:
                                    await self.reload(name)
                                except GuardrailBlocked:
                                    raise
                                except Exception:
                                    log.exception("插件热重载失败: %s", p)
                                break
            except asyncio.CancelledError:
                raise
            except GuardrailBlocked:
                raise
            except Exception:
                log.exception("插件目录监听异常退出")

        self._watch_task = asyncio.create_task(_loop())
        log.info("插件目录监听已启动: %s", user_dir)

    async def stop(self) -> None:
        """停止目录监听任务（进程退出前调用）。"""
        if self._watch_task is not None:
            self._watch_task.cancel()
            try:
                await self._watch_task
            except (asyncio.CancelledError, Exception):
                pass
            self._watch_task = None

    # ---- 上下文构造 ----

    def _build_ctx(self) -> PluginContext:
        """重建运行期上下文，并注入 commands 与 is_owner_fn。"""
        ctx = self.ctx_builder()
        if ctx is not None:
            ctx.commands = self._all_commands()
            ctx.is_owner_fn = self._is_owner
            ctx.person_id_of = self._person_id_of
        return ctx

    async def _person_id_of(self, msg: ChatMessage) -> str:
        """把平台账号解析为内部 person_id（与固化/召回使用同一标识，保证记忆互通）。"""
        row = await self.db.query_one(
            "SELECT person_id FROM bindings WHERE platform=? AND external_id=?",
            (msg.platform.value, msg.sender_id),
        )
        if row:
            return row["person_id"]
        return f"{msg.platform.value}:{msg.sender_id}"  # 与 consolidate._resolve_person 兜底一致

    def _all_commands(self) -> list[Command]:
        """收集全部插件注册的命令元数据（help 插件使用）。"""
        commands: list[Command] = []
        for plugin in self._plugins.values():
            commands.extend(plugin.commands)
        return commands

    async def _is_owner(self, msg: ChatMessage) -> bool:
        """拥有者判断：settings.owner_binding 匹配，或 bindings 表中 is_owner。"""
        if settings.owner_binding:
            platform, _, ext = settings.owner_binding.partition(":")
            if platform == msg.platform.value and ext == msg.sender_id:
                return True
        row = await self.db.query_one(
            "SELECT is_owner FROM bindings WHERE platform=? AND external_id=?",
            (msg.platform.value, msg.sender_id),
        )
        return bool(row and row.get("is_owner"))

    # ---- 消息分发 ----

    async def dispatch_message(self, msg: ChatMessage) -> bool:
        """分发一条消息：先跑 on_message 规则，再匹配斜杠命令。

        返回 True 表示消息已被插件消费（编排器不再走 LLM）。
        """
        ctx = self._build_ctx()
        if await self._run_rules(ctx, msg):
            return True
        return await self._run_commands(ctx, msg)

    async def _run_rules(self, ctx: PluginContext, msg: ChatMessage) -> bool:
        """按 priority 从高到低执行规则；返回 str 则发送并停止。"""
        rules: list[Rule] = []
        for name, plugin in self._plugins.items():
            if self._enabled.get(name, True):
                rules.extend(plugin.rules)
        rules.sort(key=lambda r: r.priority, reverse=True)
        for rule in rules:
            # 无 pattern 或正则命中才执行
            if rule.pattern is not None and not re.search(rule.pattern, msg.raw_text):
                continue
            try:
                result = await rule.fn(ctx, msg)
            except StopProcessing:
                return True
            except GuardrailBlocked:
                raise
            except Exception:
                log.exception("插件规则执行异常: %s", rule)
                continue
            if isinstance(result, str):
                await ctx.reply(msg, result)
                return True
            if result is not None:
                log.warning("插件规则返回了非字符串结果，视为已消费")
                return True
        return False

    async def _run_commands(self, ctx: PluginContext, msg: ChatMessage) -> bool:
        """匹配斜杠命令：文本以 / 开头，第一个词为命令名（含别名）。"""
        text = msg.raw_text.strip()
        if not text.startswith("/"):
            return False
        parts = text[1:].split(maxsplit=1)
        if not parts:
            return False
        token, args = parts[0], (parts[1] if len(parts) > 1 else "")
        found = self._find_command(token)
        if found is None:
            return False
        cmd, prefix_args = found
        if prefix_args:
            args = f"{prefix_args} {args}".strip()
        # 权限校验：owner 命令仅拥有者可执行
        if cmd.permission == "owner" and not await self._is_owner(msg):
            return False
        try:
            result = await cmd.fn(ctx, msg, args)
        except StopProcessing:
            return True
        except GuardrailBlocked:
            raise
        except Exception:
            log.exception("插件命令执行异常: /%s", cmd.name)
            return True
        if isinstance(result, str):
            await ctx.reply(msg, result)
        return True

    def _find_command(self, token: str) -> tuple[Command, str] | None:
        """先精确匹配命令名/别名，再尝试前缀匹配（兼容中文无空格命令）。"""
        for plugin in self._plugins.values():
            if not self._enabled.get(plugin.name, True):
                continue
            for cmd in plugin.commands:
                if token in (cmd.name,) + cmd.aliases:
                    return cmd, ""
        for plugin in self._plugins.values():
            if not self._enabled.get(plugin.name, True):
                continue
            for cmd in plugin.commands:
                for name in (cmd.name,) + cmd.aliases:
                    if token.startswith(name) and len(token) > len(name):
                        return cmd, token[len(name):]
        return None

    # ---- LLM 工具桥接 ----

    def _enabled_plugins(self) -> list[BotPlugin]:
        """当前启用的插件实例列表。"""
        return [p for name, p in self._plugins.items() if self._enabled.get(name, True)]

    def get_tools(self) -> list[dict]:
        """转 OpenAI function calling 格式。"""
        tools: list[dict] = []
        for plugin in self._enabled_plugins():
            for tool in plugin.tools:
                tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": tool.parameters,
                        },
                    }
                )
        return tools

    def is_sensitive(self, name: str) -> bool:
        """工具是否标记为敏感（调用需主人审批）。"""
        for plugin in self._enabled_plugins():
            for tool in plugin.tools:
                if tool.name == name:
                    return bool(tool.sensitive)
        return False

    async def invoke_tool(self, name: str, arguments_json: str, msg: ChatMessage | None = None) -> str:
        """调用 LLM 工具；异常返回错误字符串，不抛出。msg 注入 ctx 供工具感知当前会话。"""
        ctx = self._build_ctx()
        if ctx is not None:
            ctx.msg = msg
        for plugin in self._enabled_plugins():
            for tool in plugin.tools:
                if tool.name != name:
                    continue
                try:
                    kwargs = json.loads(arguments_json or "{}")
                    if not isinstance(kwargs, dict):
                        return "工具参数必须是 JSON 对象"
                    result = await tool.fn(ctx, **kwargs)
                    return str(result) if result is not None else ""
                except GuardrailBlocked:
                    raise
                except Exception as exc:
                    log.exception("工具 %s 执行出错", name)
                    return f"工具执行出错：{exc}"
        return f"未知工具：{name}"

    def list_plugins(self) -> list[dict]:
        """插件清单：name/description/version/author/enabled。"""
        return [
            {
                "name": plugin.name,
                "description": plugin.description,
                "version": plugin.version,
                "author": plugin.author,
                "enabled": self._enabled.get(plugin.name, True),
            }
            for plugin in self._plugins.values()
        ]
