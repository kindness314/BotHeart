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
from copy import copy
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

from botheart.config import settings
from botheart.core.bus import EVENT_PLUGIN_LOADED, EVENT_PLUGIN_UNLOADED, EventBus
from botheart.core.tool_policy import parse_tool_arguments
from botheart.logging import get_logger
from botheart.guardrails import GuardrailBlocked
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform

from botheart.plugins.base import BotPlugin, Command, PluginContext, Rule, StopProcessing
from botheart.plugins.session_policy import PluginSessionPolicy

log = get_logger(__name__)


class PluginLoader:
    """插件加载与消息分发。"""

    def __init__(self, db, ctx_builder: Callable[[], PluginContext]):
        self.db = db
        self.ctx_builder = ctx_builder
        self._plugins: dict[str, BotPlugin] = {}  # 插件名 -> 实例
        self._modules: dict[str, ModuleType] = {}  # 插件名 -> 模块
        self._paths: dict[str, tuple[str, Path]] = {}  # 插件名 -> (导入名, 文件路径)
        self._builtin_names: set[str] = set()  # 内置插件名（禁止用户插件同名劫持）
        self._trusted_extension_plugins: set[str] = set()  # 允许调用 register_extensions 的内置与运维扩展插件
        self._reload_lock = asyncio.Lock()
        self._enabled: dict[str, bool] = {}  # 插件名 -> 是否启用（内存缓存）
        self._setup_errors: dict[str, str] = {}
        self.session_policy = PluginSessionPolicy(db)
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
        # 用户插件：settings.data_dir/plugins/*.py（首次自动创建目录；忽略 _ 开头与符号链接）
        user_dir = (settings.data_dir / "plugins").resolve()
        user_dir.mkdir(parents=True, exist_ok=True)
        for path in sorted(user_dir.glob("*.py")):
            if path.name.startswith("_") or path.is_symlink():
                continue
            if path.resolve().parent != user_dir:
                continue
            found.append((f"botheart_user_plugins.{path.stem}", path))
        # 可选外部扩展目录：BOTHEART_EXTRA_PLUGINS_DIR（支持单文件 *.py 与子包 */plugin.py）
        extra_raw = (getattr(settings, "extra_plugins_dir", "") or "").strip()
        if extra_raw:
            extra_dir = Path(extra_raw).expanduser().resolve()
            if extra_dir.is_dir():
                extra_str = str(extra_dir)
                if extra_str not in sys.path:
                    sys.path.append(extra_str)
                for path in sorted(extra_dir.glob("*.py")):
                    if not path.name.startswith("_") and not path.is_symlink():
                        found.append((f"botheart_ext_plugins.{path.stem}", path))
                for sub in sorted(extra_dir.iterdir()):
                    if sub.is_dir() and not sub.is_symlink() and not sub.name.startswith(("_", ".")):
                        entry = sub / "plugin.py"
                        if entry.is_file() and not entry.is_symlink():
                            sub_str = str(sub)
                            if sub_str not in sys.path:
                                sys.path.append(sub_str)
                            found.append((f"botheart_ext_plugins.{sub.name}", entry))
        return found

    def _import_module(self, import_name: str, path: Path) -> ModuleType:
        """按文件路径导入模块（内置/用户插件统一处理，支持重复导入）。"""
        spec = importlib.util.spec_from_file_location(import_name, str(path))
        if spec is None or spec.loader is None:
            raise ImportError(f"无法解析模块: {path}")
        module = importlib.util.module_from_spec(spec)
        previous = sys.modules.get(import_name)
        sys.modules[import_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            if previous is None:
                sys.modules.pop(import_name, None)
            else:
                sys.modules[import_name] = previous
            raise
        return module

    def _conflicting_tool_name(self, plugin: BotPlugin, *, ignore_plugin: str = "") -> str | None:
        existing: set[str] = set()
        for pname, other in self._plugins.items():
            if pname == ignore_plugin:
                continue
            for t in other.tools:
                existing.add(t.name)
        seen_in_self: set[str] = set()
        for t in plugin.tools:
            if t.name in existing or t.name in seen_in_self:
                return t.name
            seen_in_self.add(t.name)
        return None

    def _conflicting_command_name(self, plugin: BotPlugin, *, ignore_plugin: str = "") -> str | None:
        existing: set[str] = set()
        for pname, other in self._plugins.items():
            if pname == ignore_plugin:
                continue
            for c in other.commands:
                existing.add(c.name.lower())
                for alias in c.aliases:
                    existing.add(alias.lower())
        seen_in_self: set[str] = set()
        for c in plugin.commands:
            for nm in (c.name, *c.aliases):
                low = nm.lower()
                if low in existing or low in seen_in_self:
                    return nm
                seen_in_self.add(low)
        return None

    async def _load_one(self, import_name: str, path: Path) -> None:
        """导入单个模块并注册其中的 plugin 实例。"""
        is_builtin = import_name.startswith("botheart.plugins.builtin.")
        is_extra_ext = import_name.startswith("botheart_ext_plugins.")
        is_user_plugin = import_name.startswith("botheart_user_plugins.")
        if is_user_plugin:
            try:
                from botheart.plugins.builtin.plugin_studio import validate_plugin_code
                src = path.read_text(encoding="utf-8")
                chk = validate_plugin_code(path.stem, src, loader=self)
                if not chk["ok"]:
                    log.error("拒绝加载未通过静态安全校验的用户插件 %s: %s", path, "; ".join(chk["errors"][:3]))
                    return
            except Exception:
                log.exception("用户插件静态安全校验失败，拒绝加载: %s", path)
                return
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
        if not is_builtin and plugin.name in self._builtin_names:
            log.error("拒绝加载用户插件 %s：不允许覆盖内置插件名 '%s'", path, plugin.name)
            sys.modules.pop(import_name, None)
            return
        if not is_builtin and plugin.name in self._plugins:
            log.error("拒绝加载用户插件 %s：插件名 '%s' 已被已加载插件占用", path, plugin.name)
            sys.modules.pop(import_name, None)
            return
        if dup := self._conflicting_tool_name(plugin, ignore_plugin=plugin.name):
            log.error("拒绝加载插件 %s（%s）：工具名 '%s' 与已加载插件冲突", plugin.name, path, dup)
            sys.modules.pop(import_name, None)
            return
        if not is_builtin and (dup_cmd := self._conflicting_command_name(plugin, ignore_plugin=plugin.name)):
            log.error("拒绝加载用户插件 %s（%s）：命令名/别名 '/%s' 与已加载插件冲突", plugin.name, path, dup_cmd)
            sys.modules.pop(import_name, None)
            return
        registered_name = plugin.name
        # 首次登记 plugin_state（默认启用）
        await self.db.execute(
            "INSERT OR IGNORE INTO plugin_state(plugin, enabled) VALUES(?, 1)",
            (registered_name,),
        )
        enabled = await self._is_enabled(registered_name)
        if is_builtin:
            self._builtin_names.add(registered_name)
        if is_builtin or is_extra_ext:
            self._trusted_extension_plugins.add(registered_name)
        self._modules[registered_name] = module
        self._paths[registered_name] = (import_name, path)
        self._enabled[registered_name] = enabled
        if enabled and not await self._setup_plugin(plugin):
            self._modules.pop(registered_name, None)
            self._paths.pop(registered_name, None)
            self._enabled.pop(registered_name, None)
            return
        if not is_builtin and (
            plugin.name != registered_name
            or self._conflicting_tool_name(plugin, ignore_plugin=registered_name)
            or self._conflicting_command_name(plugin, ignore_plugin=registered_name)
        ):
            log.error("拒绝加载插件 %s：setup 阶段存在非法命名或工具/命令冲突", registered_name)
            if enabled:
                await self._teardown_plugin(plugin)
            self._modules.pop(registered_name, None)
            self._paths.pop(registered_name, None)
            self._enabled.pop(registered_name, None)
            sys.modules.pop(import_name, None)
            return
        self._plugins[registered_name] = plugin
        await self._emit(EVENT_PLUGIN_LOADED, registered_name)
        log.info("插件已加载: %s v%s（启用=%s）", registered_name, plugin.version, enabled)

    async def _setup_plugin(self, plugin: BotPlugin) -> bool:
        mod = self._modules.get(plugin.name)
        if mod is not None and plugin.name in self._trusted_extension_plugins:
            reg_fn = getattr(mod, "register_extensions", None)
            if callable(reg_fn):
                from botheart.core.extensions import extensions
                try:
                    reg_fn(extensions)
                except Exception as exc:
                    self._setup_errors[plugin.name] = f"{type(exc).__name__}: {exc}"[:200]
                    log.exception("插件注册扩展失败: %s", plugin.name)
                    await self._teardown_plugin(plugin)
                    return False
        if plugin._setup is not None:
            try:
                await plugin._setup(self._build_ctx(plugin.name))
            except Exception as exc:
                self._setup_errors[plugin.name] = f"{type(exc).__name__}: {exc}"[:200]
                log.exception("插件初始化失败: %s", plugin.name)
                await self._teardown_plugin(plugin)
                return False
        self._setup_errors.pop(plugin.name, None)
        return True

    async def _teardown_plugin(self, plugin: BotPlugin) -> None:
        mod = self._modules.get(plugin.name)
        if mod is not None and plugin.name in self._trusted_extension_plugins:
            unreg_fn = getattr(mod, "unregister_extensions", None)
            if callable(unreg_fn):
                from botheart.core.extensions import extensions
                try:
                    unreg_fn(extensions)
                except Exception:
                    log.exception("插件注销扩展失败: %s", plugin.name)
        if plugin._teardown is not None:
            try:
                await plugin._teardown(self._build_ctx(plugin.name))
            except Exception:
                log.exception("插件清理失败: %s", plugin.name)

    async def load_all(self) -> None:
        """发现并加载所有插件（内置 + 用户目录）。"""
        await self.session_policy.load()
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
        async with self._reload_lock:
            plugin = self._plugins.get(name)
            if plugin is None:
                raise KeyError(f"未知插件: {name}")
            previous_error = self._setup_errors.get(name)
            was_failed = previous_error is not None
            if self._enabled.get(name, True) == enabled and not (enabled and was_failed):
                return
            if enabled and not await self._setup_plugin(plugin):
                raise ValueError(f"插件 {name} 初始化失败：{self._setup_errors[name]}")
            try:
                await self.db.execute(
                    "INSERT INTO plugin_state(plugin, enabled) VALUES(?, ?) "
                    "ON CONFLICT(plugin) DO UPDATE SET enabled=excluded.enabled",
                    (name, 1 if enabled else 0),
                )
            except Exception:
                if enabled:
                    if previous_error is not None:
                        self._setup_errors[name] = previous_error
                    await self._teardown_plugin(plugin)
                raise
            self._enabled[name] = enabled
            if enabled:
                await self._emit(EVENT_PLUGIN_LOADED, name)
                log.info("插件已启用: %s", name)
            else:
                if not was_failed:
                    await self._teardown_plugin(plugin)
                await self._emit(EVENT_PLUGIN_UNLOADED, name)
                log.info("插件已禁用: %s", name)

    async def _reload_unlocked(self, name: str, *, raise_on_setup_error: bool = False) -> None:
        if name not in self._plugins:
            raise KeyError(f"未知插件: {name}")
        old_plugin = self._plugins[name]
        old_module = self._modules[name]
        import_name, path = self._paths[name]
        enabled = self._enabled.get(name, True)
        if import_name.startswith("botheart_user_plugins."):
            from botheart.plugins.builtin.plugin_studio import validate_plugin_code
            chk = validate_plugin_code(name, path.read_text(encoding="utf-8"), loader=self)
            if not chk["ok"]:
                raise ValueError(f"用户插件 {name} 重载未通过安全校验：" + "；".join(chk["errors"][:3]))
        module = self._import_module(import_name, path)
        new_plugin = getattr(module, "plugin", None)
        if not isinstance(new_plugin, BotPlugin) or new_plugin.name != name:
            sys.modules[import_name] = old_module
            raise ValueError(f"插件 {name} 重载后缺少同名 plugin 实例")
        if dup := self._conflicting_tool_name(new_plugin, ignore_plugin=name):
            sys.modules[import_name] = old_module
            raise ValueError(f"插件 {name} 重载失败：工具名 '{dup}' 冲突")
        if name not in self._builtin_names and (
            dup_cmd := self._conflicting_command_name(new_plugin, ignore_plugin=name)
        ):
            sys.modules[import_name] = old_module
            raise ValueError(f"插件 {name} 重载失败：命令名/别名 '/{dup_cmd}' 冲突")
        had_setup_error = name in self._setup_errors
        if enabled and not had_setup_error:
            await self._teardown_plugin(old_plugin)
        # 先切换 _modules 供 _setup_plugin 注册扩展，待 setup 成功后再发布新 plugin 实例，避免暴露未初始化插件
        self._modules[name] = module
        if enabled and not await self._setup_plugin(new_plugin):
            err = self._setup_errors.get(name, "setup failed")
            self._plugins[name] = old_plugin
            self._modules[name] = old_module
            sys.modules[import_name] = old_module
            if not had_setup_error:
                await self._setup_plugin(old_plugin)
            if raise_on_setup_error:
                raise RuntimeError(f"插件初始化失败: {err}")
            return
        if name not in self._builtin_names and (
            new_plugin.name != name
            or self._conflicting_tool_name(new_plugin, ignore_plugin=name)
            or self._conflicting_command_name(new_plugin, ignore_plugin=name)
        ):
            if enabled:
                await self._teardown_plugin(new_plugin)
            self._plugins[name] = old_plugin
            self._modules[name] = old_module
            sys.modules[import_name] = old_module
            if enabled and not had_setup_error:
                await self._setup_plugin(old_plugin)
            raise ValueError(f"插件 {name} 重载 setup 阶段存在非法命名或工具/命令冲突")
        self._plugins[name] = new_plugin
        await self._emit(EVENT_PLUGIN_LOADED, name)
        log.info("插件已重载: %s", name)

    async def reload(self, name: str, *, raise_on_setup_error: bool = False) -> None:
        """重新加载插件（源码热更新后调用，串行加锁且 setup 失败自动回滚）。"""
        async with self._reload_lock:
            await self._reload_unlocked(name, raise_on_setup_error=raise_on_setup_error)

    async def _load_or_reload_user_plugin_unlocked(self, path: Path) -> str:
        if path.is_symlink():
            raise ValueError(f"禁止加载符号链接用户插件: {path}")
        resolved = path.resolve()
        user_dir = (settings.data_dir / "plugins").resolve()
        if resolved.parent != user_dir or resolved.suffix != ".py" or resolved.name.startswith("_"):
            raise ValueError(f"非法用户插件路径: {path}")
        import_name = f"botheart_user_plugins.{resolved.stem}"

        existing_to_reload: str | None = None
        for existing_name, (_imp, mod_path) in list(self._paths.items()):
            if Path(mod_path).resolve() == resolved:
                existing_to_reload = existing_name
                break
        if existing_to_reload is not None:
            await self._reload_unlocked(existing_to_reload, raise_on_setup_error=True)
            return existing_to_reload

        from botheart.plugins.builtin.plugin_studio import validate_plugin_code
        chk = validate_plugin_code(resolved.stem, resolved.read_text(encoding="utf-8"), loader=self)
        if not chk["ok"]:
            raise ValueError("用户插件未通过安全校验：" + "；".join(chk["errors"][:3]))

        prev_mod = sys.modules.get(import_name)
        module = self._import_module(import_name, resolved)
        plugin = getattr(module, "plugin", None)
        if not isinstance(plugin, BotPlugin):
            if prev_mod is not None:
                sys.modules[import_name] = prev_mod
            else:
                sys.modules.pop(import_name, None)
            raise ValueError("模块顶层缺少 plugin = BotPlugin(...) 实例")
        if plugin.name in self._builtin_names:
            if prev_mod is not None:
                sys.modules[import_name] = prev_mod
            else:
                sys.modules.pop(import_name, None)
            raise ValueError(f"不允许覆盖内置插件名 '{plugin.name}'")
        if plugin.name in self._plugins:
            if prev_mod is not None:
                sys.modules[import_name] = prev_mod
            else:
                sys.modules.pop(import_name, None)
            raise ValueError(f"插件名 '{plugin.name}' 已被其他文件占用")
        if dup := self._conflicting_tool_name(plugin, ignore_plugin=plugin.name):
            if prev_mod is not None:
                sys.modules[import_name] = prev_mod
            else:
                sys.modules.pop(import_name, None)
            raise ValueError(f"工具名 '{dup}' 与已加载插件冲突")
        if dup_cmd := self._conflicting_command_name(plugin, ignore_plugin=plugin.name):
            if prev_mod is not None:
                sys.modules[import_name] = prev_mod
            else:
                sys.modules.pop(import_name, None)
            raise ValueError(f"命令名/别名 '/{dup_cmd}' 与已加载插件冲突")
        registered_name = plugin.name
        await self.db.execute(
            "INSERT OR IGNORE INTO plugin_state(plugin, enabled) VALUES(?, 1)",
            (registered_name,),
        )
        enabled = await self._is_enabled(registered_name)
        self._modules[registered_name] = module
        self._paths[registered_name] = (import_name, resolved)
        self._enabled[registered_name] = enabled
        if enabled and not await self._setup_plugin(plugin):
            err = self._setup_errors.pop(registered_name, "setup failed")
            self._modules.pop(registered_name, None)
            self._paths.pop(registered_name, None)
            self._enabled.pop(registered_name, None)
            sys.modules.pop(import_name, None)
            raise RuntimeError(f"插件初始化失败: {err}")
        if (
            plugin.name != registered_name
            or self._conflicting_tool_name(plugin, ignore_plugin=registered_name)
            or self._conflicting_command_name(plugin, ignore_plugin=registered_name)
        ):
            if enabled:
                await self._teardown_plugin(plugin)
            self._modules.pop(registered_name, None)
            self._paths.pop(registered_name, None)
            self._enabled.pop(registered_name, None)
            sys.modules.pop(import_name, None)
            raise ValueError(f"用户插件 '{registered_name}' 在 setup 阶段存在非法命名或工具/命令冲突")
        self._plugins[registered_name] = plugin
        await self._emit(EVENT_PLUGIN_LOADED, registered_name)
        log.info("用户插件已热安装: %s v%s（启用=%s）", registered_name, plugin.version, enabled)
        return registered_name

    async def load_or_reload_user_plugin(self, path: Path) -> str:
        """热安装或热重载 data/plugins 下的单文件用户插件，失败时抛异常并保持旧状态干净（串行加锁防 watchfiles 竞态，R7-03）。"""
        async with self._reload_lock:
            return await self._load_or_reload_user_plugin_unlocked(path)

    async def install_user_plugin_code(self, target: Path, code: str) -> str:
        """在 _reload_lock 保护下原子落盘并热加载用户插件，失败时同锁内完整回滚磁盘与内存，消除与 watch() 竞态。"""
        import os
        import tempfile

        async with self._reload_lock:
            if target.is_symlink():
                raise ValueError("禁止操作符号链接插件文件")
            resolved = target.resolve()
            user_dir = (settings.data_dir / "plugins").resolve()
            if resolved.parent != user_dir or resolved.suffix != ".py" or resolved.name.startswith("_"):
                raise ValueError(f"非法用户插件路径: {target}")
            existed = resolved.is_file()
            previous_content = resolved.read_text(encoding="utf-8") if existed else None

            def _atomic_write(dest: Path, text: str) -> None:
                fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.stem}.", suffix=".tmp", dir=str(dest.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(text)
                    os.replace(tmp_name, dest)
                except BaseException:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                    raise

            _atomic_write(resolved, code)
            try:
                return await self._load_or_reload_user_plugin_unlocked(resolved)
            except Exception:
                if previous_content is not None:
                    try:
                        _atomic_write(resolved, previous_content)
                        await self._load_or_reload_user_plugin_unlocked(resolved)
                    except Exception:
                        log.exception("用户插件回滚恢复失败: %s", resolved)
                else:
                    try:
                        resolved.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

    async def unload_user_plugin(self, name: str, *, remove_file: Path | None = None) -> tuple[bool, bool] | bool:
        """热卸载一个已加载的用户插件（拒绝内置插件）；可选在锁内同步删除源文件防 watch 竞态。"""
        if name in self._builtin_names:
            raise ValueError(f"不允许卸载内置插件 '{name}'")
        async with self._reload_lock:
            plugin = self._plugins.pop(name, None)
            unloaded = False
            if plugin is not None:
                was_enabled = self._enabled.pop(name, True)
                had_err = self._setup_errors.pop(name, None) is not None
                if was_enabled and not had_err:
                    await self._teardown_plugin(plugin)
                self._modules.pop(name, None)
                imp_path = self._paths.pop(name, None)
                if imp_path is not None:
                    sys.modules.pop(imp_path[0], None)
                await self._emit(EVENT_PLUGIN_UNLOADED, name)
                log.info("用户插件已卸载: %s", name)
                unloaded = True
            removed = False
            if remove_file is not None and not remove_file.is_symlink() and remove_file.is_file():
                user_dir = (settings.data_dir / "plugins").resolve()
                if remove_file.resolve().parent != user_dir:
                    raise ValueError(f"非法用户插件删除路径: {remove_file}")
                remove_file.unlink(missing_ok=True)
                removed = True
            return (unloaded, removed) if remove_file is not None else unloaded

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
                        raw_p = Path(path)
                        if raw_p.is_symlink():
                            continue
                        p = raw_p.resolve()
                        if p.suffix != ".py":
                            continue
                        matched = False
                        for name, (_import_name, mod_path) in list(self._paths.items()):
                            if Path(mod_path).resolve() == p:
                                matched = True
                                try:
                                    await self.reload(name)
                                except GuardrailBlocked:
                                    raise
                                except Exception:
                                    log.exception("插件热重载失败: %s", p)
                                break
                        if not matched and p.is_file() and p.parent == user_dir.resolve() and not p.name.startswith("_"):
                            try:
                                await self.load_or_reload_user_plugin(p)
                            except GuardrailBlocked:
                                raise
                            except Exception:
                                log.exception("新用户插件热加载失败: %s", p)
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

    async def shutdown(self) -> None:
        await self.stop()
        for name, plugin in self._plugins.items():
            if self._enabled.get(name, True) and name not in self._setup_errors:
                await self._teardown_plugin(plugin)

    # ---- 上下文构造 ----

    def _build_ctx(
        self, plugin_name: str | None = None, msg: ChatMessage | None = None,
        *, channel_key: str | None = None,
    ) -> PluginContext:
        """每次调用独立绑定来源插件；后台任务持有的上下文也实时复核发送目标。"""
        original = self.ctx_builder()
        if original is None:
            return None
        # 即便 builder 返回同一个对象，也不能共享可变的 msg/插件权限身份。
        ctx = copy(original)
        ctx.msg = msg
        current_channel = msg.channel.key() if msg is not None else channel_key
        ctx.commands = self._all_commands(current_channel)
        ctx.is_owner_fn = self._is_owner
        ctx.person_id_of = self._person_id_of
        if plugin_name is not None:
            previous_permission = ctx.send_permission
            ctx.send_permission = lambda channel: (
                self.is_allowed(plugin_name, channel.key())
                and (previous_permission is None or previous_permission(channel))
            )
        return ctx

    def is_allowed(self, plugin_name: str, channel_key: str | None) -> bool:
        """总开关优先于默认策略与会话覆盖。"""
        return (plugin_name not in self._setup_errors and self._enabled.get(plugin_name, True)
                and self.session_policy.is_allowed(plugin_name, channel_key))

    async def _person_id_of(self, msg: ChatMessage) -> str:
        """把平台账号解析为内部 person_id（与固化/召回使用同一标识，保证记忆互通）。"""
        row = await self.db.query_one(
            "SELECT person_id FROM bindings WHERE platform=? AND external_id=?",
            (msg.platform.value, msg.sender_id),
        )
        if row:
            return row["person_id"]
        return f"{msg.platform.value}:{msg.sender_id}"  # 与 consolidate._resolve_person 兜底一致

    def _all_commands(self, channel_key: str | None = None) -> list[Command]:
        """仅向 help 等插件提供当前会话可执行的命令元数据。"""
        commands: list[Command] = []
        for name, plugin in self._plugins.items():
            if self.is_allowed(name, channel_key):
                commands.extend(plugin.commands)
        return commands

    async def _is_owner(self, msg: ChatMessage) -> bool:
        """拥有者判断：伴侣端优先走精确设备+私聊配对校验（P1-03/P2-01），其余平台核验 settings/bindings。"""
        if msg.platform == Platform.COMPANION:
            if (
                msg.channel.channel_type != ChannelType.PRIVATE
                or msg.paired_qq is None
                or msg.paired_qq.channel_type != ChannelType.PRIVATE
                or msg.sender_id != msg.channel.channel_id
                or not msg.companion_device_id
            ):
                return False
            from botheart.identity.companion import CompanionDevices

            pq = msg.paired_qq
            pairing = await CompanionDevices(self.db).authorized_pairing_match(
                msg.channel.channel_id,
                pq.platform.value,
                pq.channel_id,
                device_id=msg.companion_device_id,
            )
            if pairing is None:
                return False
            row = await self.db.query_one(
                "SELECT person_id FROM bindings WHERE platform=? AND external_id=?",
                (msg.platform.value, msg.sender_id),
            )
            if row and row.get("person_id") and pairing.get("person_id") and row["person_id"] != pairing["person_id"]:
                return False
            if settings.matches_owner(pq.platform.value, pq.channel_id):
                return True
            qq_row = await self.db.query_one(
                "SELECT person_id, is_owner FROM bindings WHERE platform=? AND external_id=?",
                (pq.platform.value, pq.channel_id),
            )
            if qq_row and qq_row.get("is_owner"):
                if pairing.get("person_id") and qq_row.get("person_id") and qq_row["person_id"] != pairing["person_id"]:
                    return False
                return True
            return False

        if settings.matches_owner(msg.platform.value, msg.sender_id):
            return True
        row = await self.db.query_one(
            "SELECT person_id, is_owner FROM bindings WHERE platform=? AND external_id=?",
            (msg.platform.value, msg.sender_id),
        )
        if row and row.get("is_owner"):
            return True
        return False

    # ---- 消息分发 ----

    async def dispatch_message(self, msg: ChatMessage) -> bool:
        """分发一条消息：先跑 on_message 规则，再匹配斜杠命令。

        返回 True 表示消息已被插件消费（编排器不再走 LLM）。
        """
        # 已知但被禁用的命令必须明确消费，避免转入 LLM 后再次尝试执行。
        text = msg.raw_text.strip()
        parts = text[1:].split(maxsplit=1) if text.startswith("/") else []
        found = self._find_command(parts[0]) if parts else None
        if found is not None and not self.is_allowed(found[0], msg.channel.key()):
            await self._build_ctx(msg=msg).reply(msg, f"插件 {found[0]} 在当前会话不可用。")
            return True
        if found is not None and found[1].permission == "owner" and not await self._is_owner(msg):
            await self._build_ctx(msg=msg).reply(msg, "这条命令仅拥有者（管理员）可执行。")
            return True
        if await self._run_rules(msg):
            return True
        return await self._run_commands(msg)

    async def dispatch_companion_command(self, msg: ChatMessage) -> tuple[bool, str]:
        """在伴侣 App 私聊中执行已注册的斜杠命令并捕获回复正文。

        未命中任何已知命令时返回 (False, "")，让诸如路径文本 /etc/hosts 继续作为普通私聊交由模型处理。
        命中命令但无权限/被禁用时明确消费并返回提示文案，不落回模型。
        """
        text = msg.raw_text.strip()
        if not text.startswith("/"):
            return False, ""
        parts = text[1:].split(maxsplit=1)
        if not parts:
            return False, ""
        token, args = parts[0], (parts[1] if len(parts) > 1 else "")
        found = self._find_command(token)
        if found is None:
            return False, ""
        plugin_name, cmd, prefix_args = found
        if not self.is_allowed(plugin_name, msg.channel.key()):
            return True, f"插件 {plugin_name} 在当前会话不可用。"
        if prefix_args:
            args = f"{prefix_args} {args}".strip()
        if cmd.permission == "owner" and not await self._is_owner(msg):
            return True, "这条命令仅拥有者（管理员）可执行。"
        ctx = self._build_ctx(plugin_name, msg)
        captured: list[str] = []
        if ctx is not None:
            orig_send_text = ctx.send_text

            async def _companion_send_text(channel: ChatChannel, reply_text: str, *, record_history: bool = True) -> None:
                if channel.key() == msg.channel.key() or channel.platform == Platform.COMPANION:
                    if reply_text:
                        captured.append(str(reply_text))
                    return
                await orig_send_text(channel, reply_text, record_history=record_history)

            ctx.send_text = _companion_send_text
        try:
            result = await cmd.fn(ctx, msg, args)
            if isinstance(result, str) and result.strip():
                captured.append(result.strip())
        except StopProcessing:
            pass
        except GuardrailBlocked:
            raise
        except Exception:
            log.exception("伴侣端插件命令执行异常: /%s", cmd.name)
            captured.append(f"命令 /{cmd.name} 执行失败，请稍后重试。")
        reply_text = "\n\n".join(part for part in captured if part).strip()
        if not reply_text:
            return True, f"命令 /{cmd.name} 未在当前会话执行（当前会话无权执行或命令无输出）。"
        return True, reply_text

    async def _run_rules(self, msg: ChatMessage) -> bool:
        """按 priority 从高到低执行规则；返回 str 则发送并停止。"""
        rules: list[tuple[str, Rule]] = []
        for name, plugin in self._plugins.items():
            if self.is_allowed(name, msg.channel.key()):
                rules.extend((name, rule) for rule in plugin.rules)
        rules.sort(key=lambda item: item[1].priority, reverse=True)
        for name, rule in rules:
            if not self.is_allowed(name, msg.channel.key()):
                continue
            # 无 pattern 或正则命中才执行
            if rule.pattern is not None and not re.search(rule.pattern, msg.raw_text):
                continue
            ctx = self._build_ctx(name, msg)
            try:
                result = await rule.fn(ctx, msg)
                if ctx._private_response_sent:
                    return True
                if isinstance(result, str):
                    await ctx.reply(msg, result)
                    return True
            except StopProcessing:
                return True
            except GuardrailBlocked:
                raise
            except Exception:
                log.exception("插件规则执行异常: %s", rule)
                continue
            if result is not None:
                log.warning("插件规则返回了非字符串结果，视为已消费")
                return True
        return False

    async def _run_commands(self, msg: ChatMessage) -> bool:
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
        plugin_name, cmd, prefix_args = found
        if not self.is_allowed(plugin_name, msg.channel.key()):
            await self._build_ctx(msg=msg).reply(msg, f"插件 {plugin_name} 在当前会话不可用。")
            return True
        if prefix_args:
            args = f"{prefix_args} {args}".strip()
        # 权限校验：owner 命令仅拥有者可执行
        if cmd.permission == "owner" and not await self._is_owner(msg):
            await self._build_ctx(msg=msg).reply(msg, "这条命令仅拥有者（管理员）可执行。")
            return True
        if not self.is_allowed(plugin_name, msg.channel.key()):
            await self._build_ctx(msg=msg).reply(msg, f"插件 {plugin_name} 在当前会话不可用。")
            return True
        ctx = self._build_ctx(plugin_name, msg)
        try:
            result = await cmd.fn(ctx, msg, args)
            if isinstance(result, str) and result:
                await ctx.reply(msg, result)
        except StopProcessing:
            return True
        except GuardrailBlocked:
            raise
        except Exception:
            log.exception("插件命令执行异常: /%s", cmd.name)
            try:
                await ctx.reply(msg, f"命令 /{cmd.name} 执行失败，请稍后重试。")
            except Exception:
                pass
            return True
        return True

    def _find_command(self, token: str) -> tuple[str, Command, str] | None:
        """匹配所有已知命令并保留插件归属；非 ASCII（中文）无空格粘连按命令名长度倒序匹配，避免 收藏 劫持 收藏删除。"""
        for pname, plugin in self._plugins.items():
            for cmd in plugin.commands:
                if token in (cmd.name,) + cmd.aliases:
                    return pname, cmd, ""
        prefix_matches: list[tuple[int, str, Command, str]] = []
        for pname, plugin in self._plugins.items():
            for cmd in plugin.commands:
                for name in (cmd.name,) + cmd.aliases:
                    if not name.isascii() and token.startswith(name) and len(token) > len(name):
                        prefix_matches.append((len(name), pname, cmd, token[len(name):]))
        if prefix_matches:
            prefix_matches.sort(key=lambda item: item[0], reverse=True)
            _, pname, cmd, rest = prefix_matches[0]
            return pname, cmd, rest
        return None

    # ---- LLM 工具桥接 ----

    def _enabled_plugins(self) -> list[BotPlugin]:
        """当前启用的插件实例列表。"""
        return [p for name, p in self._plugins.items() if self._enabled.get(name, True)]

    _OWNER_ONLY_TOOL_PLUGINS = frozenset({"agenda", "github_watch", "ysu", "plugin_studio", "agentmeter", "life_plan"})
    _OWNER_PRIVATE_ONLY_TOOL_PLUGINS = frozenset({"agenda", "github_watch", "ysu", "plugin_studio", "agentmeter", "life_plan"})

    @staticmethod
    def _ysu_channel_allowed(channel_key: str | None, msg: ChatMessage | None = None) -> bool:
        if not settings.ysu_owner_channel:
            return False
        if channel_key and channel_key == settings.ysu_owner_channel:
            return True
        if msg is not None:
            return (
                msg.platform == Platform.COMPANION
                and msg.channel.channel_type == ChannelType.PRIVATE
                and msg.paired_qq is not None
                and msg.paired_qq.key() == settings.ysu_owner_channel
            )
        return bool(channel_key and channel_key.startswith("companion:private:"))

    def get_tools(
        self, channel_key: str | None = None, *, is_owner: bool | None = None
    ) -> list[dict]:
        """仅暴露指定会话（及角色）可用的工具；按会话/角色静态稳定，不破坏 KV Prefix Cache。"""
        tools: list[dict] = []
        is_group = ":group:" in (channel_key or "")
        for pname, plugin in self._plugins.items():
            if not self.is_allowed(pname, channel_key):
                continue
            if not is_owner and pname in self._OWNER_ONLY_TOOL_PLUGINS:
                continue
            if is_group and pname in self._OWNER_PRIVATE_ONLY_TOOL_PLUGINS:
                continue
            if pname == 'ysu' and not self._ysu_channel_allowed(channel_key):
                continue
            if pname == 'autonomous_reading' and not settings.reading_enabled:
                continue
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

    async def authorize_tool(
        self,
        name: str,
        msg: ChatMessage | None,
        channel_key: str | None = None,
    ) -> str | None:
        """在提交审批或执行前预校验工具是否存在、已启用及符合会话/拥有者权限；通过返回 None，否则返回拒绝原因。"""
        effective_channel = channel_key or (msg.channel.key() if msg is not None else None)
        is_group = (
            msg is not None and msg.channel.channel_type == ChannelType.GROUP
        ) or (":group:" in (effective_channel or ""))
        for pname, plugin in self._plugins.items():
            if not self._enabled.get(pname, True):
                continue
            for tool in plugin.tools:
                if tool.name != name:
                    continue
                if effective_channel and not self.is_allowed(pname, effective_channel):
                    return f"工具 {name} 在当前会话不可用"
                if pname in self._OWNER_ONLY_TOOL_PLUGINS:
                    if msg is None or not await self._is_owner(msg):
                        return f"工具 {name} 仅拥有者可用"
                if is_group and pname in self._OWNER_PRIVATE_ONLY_TOOL_PLUGINS:
                    return f"工具 {name} 仅允许在拥有者私聊使用"
                if pname == "ysu" and not self._ysu_channel_allowed(effective_channel, msg):
                    return f"工具 {name} 在当前会话不可用"
                if pname == "autonomous_reading" and not settings.reading_enabled:
                    return "阅读功能已关闭"
                return None
        return f"未知或未启用的工具: {name}"

    def requires_approval(self, name: str, *, is_owner_private: bool = False) -> bool:
        """分层审批判定：
        1. 内置插件按 tool_policy.classify_tool 判定；
        2. 经主人审批安装的 data/plugins 用户插件中，显式非敏感工具在拥有者私聊免重复审批；
        3. 任何 sensitive=True 工具、未登记外部插件、以及非拥有者/群聊中的用户插件工具均须人工审批。
        """
        from botheart.core.tool_policy import classify_tool
        import botheart.plugins.builtin as builtin_pkg

        builtin_dir = Path(builtin_pkg.__file__).resolve().parent
        user_dir = (settings.data_dir / "plugins").resolve()
        for pname, plugin in self._plugins.items():
            if not self._enabled.get(pname, True):
                continue
            for tool in plugin.tools:
                if tool.name != name:
                    continue
                if bool(tool.sensitive):
                    return True
                source = self._paths.get(pname)
                if not source:
                    return True
                module, path = source
                resolved = path.resolve()
                if module == f"botheart.plugins.builtin.{path.stem}" and resolved.parent == builtin_dir:
                    return classify_tool(pname, name, False) != "auto"
                if is_owner_private and resolved.parent == user_dir and module.startswith("botheart_user_plugins."):
                    return False
                return True
        return True

    async def execute_command_captured(self, msg: ChatMessage, command_name: str, args: str = "") -> tuple[bool, str]:
        """按命令名执行指定插件命令并捕获所有回复文本（不经外部适配器直发），供自然语言桥接调用。"""
        token = (command_name or "").strip().lstrip("/")
        if not token:
            return False, "请提供要执行的命令名。"
        found = self._find_command(token)
        if found is None:
            return False, f"未找到命令 /{token}。"
        plugin_name, cmd, prefix_args = found
        if not self.is_allowed(plugin_name, msg.channel.key()):
            return False, f"插件 {plugin_name} 在当前会话不可用。"
        if cmd.permission == "owner" and not await self._is_owner(msg):
            return False, "这条命令仅拥有者（管理员）可执行。"
        full_args = f"{prefix_args} {args}".strip() if prefix_args else (args or "").strip()
        ctx = self._build_ctx(plugin_name, msg)
        captured: list[str] = []
        if ctx is not None:
            orig_send_text = ctx.send_text

            async def _capture_send_text(channel: ChatChannel, reply_text: str, *, record_history: bool = True) -> None:
                if channel.key() == msg.channel.key():
                    if reply_text:
                        captured.append(str(reply_text))
                    return
                await orig_send_text(channel, reply_text, record_history=record_history)

            ctx.send_text = _capture_send_text
        try:
            result = await cmd.fn(ctx, msg, full_args)
            if isinstance(result, str) and result.strip():
                captured.append(result.strip())
        except StopProcessing:
            pass
        except GuardrailBlocked:
            raise
        except Exception:
            log.exception("桥接执行插件命令异常: /%s", cmd.name)
            return False, f"命令 /{cmd.name} 执行失败，请稍后重试。"
        reply_text = "\n\n".join(part for part in captured if part).strip()
        if not reply_text:
            return False, f"命令 /{cmd.name} 未在当前会话执行（当前会话无权执行或命令无输出）。"
        return True, reply_text

    async def invoke_tool(
        self, name: str, arguments_json: str, msg: ChatMessage | None = None,
        *, channel_key: str | None = None,
    ) -> str:
        """调用前重新授权；channel_key 仅供内部审批回调传递可信来源，不伪造 msg。"""
        if msg is not None:
            actual_channel = msg.channel.key()
            if channel_key is not None and channel_key != actual_channel:
                return json.dumps({"error": "工具来源会话与当前消息不一致"}, ensure_ascii=False)
            channel_key = actual_channel
        for pname, plugin in self._plugins.items():
            for tool in plugin.tools:
                if tool.name != name:
                    continue
                if not self.is_allowed(pname, channel_key):
                    return json.dumps({"error": f"插件 {pname} 在当前会话不可用"}, ensure_ascii=False)
                if pname == 'autonomous_reading' and not settings.reading_enabled:
                    return json.dumps({"error": "自主阅读插件当前未启用"}, ensure_ascii=False)
                if pname == 'ysu' and not self._ysu_channel_allowed(channel_key, msg):
                    return json.dumps({"error": "当前会话不能调用燕大查询工具"}, ensure_ascii=False)
                if pname in self._OWNER_ONLY_TOOL_PLUGINS and (msg is None or not await self._is_owner(msg)):
                    return json.dumps({"error": f"工具 {name} 仅限拥有者使用"}, ensure_ascii=False)
                if pname in self._OWNER_PRIVATE_ONLY_TOOL_PLUGINS and (
                    msg is None or msg.channel.channel_type != ChannelType.PRIVATE
                ):
                    return json.dumps({"error": f"工具 {name} 仅限拥有者私聊使用"}, ensure_ascii=False)
                try:
                    kwargs = parse_tool_arguments(arguments_json)
                except (ValueError, TypeError):
                    return json.dumps({'error': '工具参数必须是 JSON 对象'}, ensure_ascii=False)
                try:
                    ctx = self._build_ctx(pname, msg, channel_key=channel_key)
                    result = await tool.fn(ctx, **kwargs)
                    return str(result) if result is not None else ""
                except GuardrailBlocked:
                    raise
                except Exception as exc:
                    log.exception("工具 %s 执行出错", name)
                    return json.dumps({"error": f"工具执行出错：{exc}"}, ensure_ascii=False)
        return json.dumps({"error": f"未知工具：{name}"}, ensure_ascii=False)

    def available_plugin_names(self, channel_key: str) -> list[str]:
        """List loaded plugins that the current conversation policy permits."""
        return sorted(name for name in self._plugins if self.is_allowed(name, channel_key))

    async def model_capabilities(self, msg: ChatMessage) -> list[dict]:
        """Describe permitted plugin tools and user-facing command routes separately."""
        channel_key = msg.channel.key()
        owner = await self._is_owner(msg)
        rows = []
        for name, plugin in sorted(self._plugins.items()):
            if not self.is_allowed(name, channel_key):
                continue
            if name == 'ysu' and (not owner or not self._ysu_channel_allowed(channel_key, msg)):
                continue
            if name in self._OWNER_PRIVATE_ONLY_TOOL_PLUGINS and msg.channel.channel_type != ChannelType.PRIVATE:
                continue
            if not owner and name in self._OWNER_ONLY_TOOL_PLUGINS:
                continue
            commands = [
                {'name': cmd.name, 'aliases': cmd.aliases, 'description': cmd.description}
                for cmd in plugin.commands if cmd.permission == 'any' or (cmd.permission == 'owner' and owner)
            ]
            tools = [tool.name for tool in plugin.tools]
            if commands or tools:
                rows.append({'plugin': name, 'description': plugin.description, 'tools': tools, 'commands': commands})
        return rows

    def list_plugins(self) -> list[dict]:
        """插件清单与当前默认/会话覆盖策略快照。"""
        return [
            {
                "name": plugin.name,
                "description": plugin.description,
                "version": plugin.version,
                "author": plugin.author,
                "enabled": self._enabled.get(plugin.name, True),
                "status": "setup_failed" if plugin.name in self._setup_errors else "ok",
                "error": self._setup_errors.get(plugin.name),
                **self.session_policy.snapshot(plugin.name),
            }
            for plugin in self._plugins.values()
        ]
