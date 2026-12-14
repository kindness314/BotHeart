"""BotHeart 运维基线工具集（Phase 0+）：持久状态盘点、只读诊断 doctor、可校验 SQLite 热备。

延迟导出子模块符号，避免 ``python -m botheart.ops.doctor`` 触发 runpy RuntimeWarning。
"""
from __future__ import annotations

from typing import Any

__all__ = [
    "BackupReceipt",
    "CheckResult",
    "DoctorReport",
    "StateItem",
    "collect_state_inventory",
    "create_verified_backup",
    "inspect_env_sources",
    "run_doctor",
    "verify_sqlite_backup",
]


def __getattr__(name: str) -> Any:
    if name in ("CheckResult", "DoctorReport", "run_doctor"):
        from botheart.ops import doctor

        return getattr(doctor, name)
    if name in ("BackupReceipt", "create_verified_backup", "verify_sqlite_backup"):
        from botheart.ops import sqlite_backup

        return getattr(sqlite_backup, name)
    if name in ("StateItem", "collect_state_inventory", "inspect_env_sources"):
        from botheart.ops import state_inventory

        return getattr(state_inventory, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
