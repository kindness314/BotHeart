"""插件会话策略：SQLite 持久化，内存快照供同步执行边界读取。"""
from __future__ import annotations

import asyncio

from botheart.schemas.message import ChannelType, Platform


class PluginSessionPolicy:
    """默认允许，群聊/私聊可单独允许或拒绝；删除覆盖即恢复继承。"""

    def __init__(self, db):
        self.db = db
        self._defaults: dict[str, bool] = {}
        self._overrides: dict[str, dict[str, bool]] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _validate_channel(channel_key: str) -> None:
        if not isinstance(channel_key, str):
            raise ValueError("channel_key 必须是会话标识")
        parts = channel_key.split(":", 2)
        if len(parts) != 3 or not parts[2].strip() or channel_key != channel_key.strip():
            raise ValueError("无效会话标识")
        try:
            Platform(parts[0])
            ChannelType(parts[1])
        except ValueError as exc:
            raise ValueError("未知平台或会话类型") from exc

    async def load(self) -> None:
        """在插件 setup 前加载持久策略；迁移前没有记录的插件保持默认允许。"""
        async with self._lock:
            defaults = await self.db.query("SELECT plugin, allowed FROM plugin_session_defaults")
            overrides = await self.db.query(
                "SELECT plugin, channel_key, allowed FROM plugin_session_overrides"
            )
            self._defaults = {row["plugin"]: bool(row["allowed"]) for row in defaults}
            grouped: dict[str, dict[str, bool]] = {}
            for row in overrides:
                grouped.setdefault(row["plugin"], {})[row["channel_key"]] = bool(row["allowed"])
            self._overrides = grouped

    async def set_default(self, plugin: str, allowed: bool) -> None:
        """先持久化，成功后立即替换执行时读取的默认策略。"""
        if not isinstance(allowed, bool):
            raise ValueError("default_allowed 必须是布尔值")
        async with self._lock:
            await self.db.execute(
                "INSERT INTO plugin_session_defaults(plugin, allowed) VALUES(?, ?) "
                "ON CONFLICT(plugin) DO UPDATE SET allowed=excluded.allowed",
                (plugin, int(allowed)),
            )
            self._defaults[plugin] = allowed

    async def set_override(self, plugin: str, channel_key: str, allowed: bool | None) -> None:
        """allowed=None 删除覆盖；True/False 分别显式允许/拒绝。"""
        self._validate_channel(channel_key)
        if allowed is not None and not isinstance(allowed, bool):
            raise ValueError("allowed 必须是布尔值或 null")
        async with self._lock:
            if allowed is None:
                await self.db.execute(
                    "DELETE FROM plugin_session_overrides WHERE plugin=? AND channel_key=?",
                    (plugin, channel_key),
                )
                overrides = self._overrides.get(plugin)
                if overrides is not None:
                    overrides.pop(channel_key, None)
                    if not overrides:
                        self._overrides.pop(plugin, None)
            else:
                await self.db.execute(
                    "INSERT INTO plugin_session_overrides(plugin, channel_key, allowed) VALUES(?, ?, ?) "
                    "ON CONFLICT(plugin, channel_key) DO UPDATE SET allowed=excluded.allowed",
                    (plugin, channel_key, int(allowed)),
                )
                self._overrides.setdefault(plugin, {})[channel_key] = allowed

    def is_allowed(self, plugin: str, channel_key: str | None) -> bool:
        default = self._defaults.get(plugin, True)
        overrides = self._overrides.get(plugin, {})
        # 无来源会话无法证明适用范围；存在任何覆盖时都不允许绕过。
        if channel_key is None:
            return default and not overrides
        try:
            self._validate_channel(channel_key)
        except ValueError:
            return False
        return overrides.get(channel_key, default)

    def snapshot(self, plugin: str) -> dict:
        return {
            "default_allowed": self._defaults.get(plugin, True),
            "overrides": [
                {"channel_key": channel_key, "allowed": allowed}
                for channel_key, allowed in sorted(self._overrides.get(plugin, {}).items())
            ],
        }
