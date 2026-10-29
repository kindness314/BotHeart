"""任务板领域常量与轻量校验工具。"""
from __future__ import annotations

import re

STATUS_TODO = "todo"
STATUS_CLAIMED = "claimed"
STATUS_IN_PROGRESS = "in_progress"
STATUS_BLOCKED = "blocked"
STATUS_DONE = "done"
STATUS_CANCELLED = "cancelled"

STATUSES = (
    STATUS_TODO,
    STATUS_CLAIMED,
    STATUS_IN_PROGRESS,
    STATUS_BLOCKED,
    STATUS_DONE,
    STATUS_CANCELLED,
)

STATUS_LABELS = {
    STATUS_TODO: "待认领",
    STATUS_CLAIMED: "已认领",
    STATUS_IN_PROGRESS: "进行中",
    STATUS_BLOCKED: "阻塞",
    STATUS_DONE: "已完成",
    STATUS_CANCELLED: "已取消",
}

# 导入/命令用的中文与英文别名统一归一到内部状态值
STATUS_ALIASES = {
    "todo": STATUS_TODO,
    "待认领": STATUS_TODO,
    "待办": STATUS_TODO,
    "未认领": STATUS_TODO,
    "claimed": STATUS_CLAIMED,
    "已认领": STATUS_CLAIMED,
    "认领": STATUS_CLAIMED,
    "in_progress": STATUS_IN_PROGRESS,
    "进行中": STATUS_IN_PROGRESS,
    "处理中": STATUS_IN_PROGRESS,
    "开始": STATUS_IN_PROGRESS,
    "blocked": STATUS_BLOCKED,
    "阻塞": STATUS_BLOCKED,
    "卡住": STATUS_BLOCKED,
    "done": STATUS_DONE,
    "完成": STATUS_DONE,
    "已完成": STATUS_DONE,
    "cancelled": STATUS_CANCELLED,
    "canceled": STATUS_CANCELLED,
    "取消": STATUS_CANCELLED,
    "已取消": STATUS_CANCELLED,
}

PRIORITY_HIGH = "high"
PRIORITY_NORMAL = "normal"
PRIORITY_LOW = "low"
PRIORITIES = (PRIORITY_HIGH, PRIORITY_NORMAL, PRIORITY_LOW)
PRIORITY_LABELS = {PRIORITY_HIGH: "高", PRIORITY_NORMAL: "中", PRIORITY_LOW: "低"}
PRIORITY_ALIASES = {
    "high": PRIORITY_HIGH,
    "高": PRIORITY_HIGH,
    "紧急": PRIORITY_HIGH,
    "重要": PRIORITY_HIGH,
    "normal": PRIORITY_NORMAL,
    "中": PRIORITY_NORMAL,
    "普通": PRIORITY_NORMAL,
    "low": PRIORITY_LOW,
    "低": PRIORITY_LOW,
    "次要": PRIORITY_LOW,
}

OPEN_STATUSES = (STATUS_TODO, STATUS_CLAIMED, STATUS_IN_PROGRESS, STATUS_BLOCKED)

# 合法状态流转；认领（todo → claimed）由 claim() 单独处理
TRANSITIONS: dict[str, set[str]] = {
    STATUS_TODO: {STATUS_CLAIMED, STATUS_CANCELLED},
    STATUS_CLAIMED: {STATUS_IN_PROGRESS, STATUS_BLOCKED, STATUS_DONE, STATUS_TODO, STATUS_CANCELLED},
    STATUS_IN_PROGRESS: {STATUS_BLOCKED, STATUS_DONE, STATUS_CLAIMED, STATUS_CANCELLED},
    STATUS_BLOCKED: {STATUS_IN_PROGRESS, STATUS_DONE, STATUS_CANCELLED},
    STATUS_DONE: {STATUS_IN_PROGRESS, STATUS_CANCELLED},
    STATUS_CANCELLED: {STATUS_TODO},
}

_ID_RE = re.compile(r"^T-(\d{1,9})$", re.IGNORECASE)


def normalize_status(value: str | None, default: str = STATUS_TODO) -> str:
    """中文/英文状态别名 → 内部状态值；未知值回退 default。"""
    if not value:
        return default
    return STATUS_ALIASES.get(str(value).strip().lower(), STATUS_ALIASES.get(str(value).strip(), default))


def normalize_priority(value: str | None, default: str = PRIORITY_NORMAL) -> str:
    if not value:
        return default
    return PRIORITY_ALIASES.get(str(value).strip().lower(), PRIORITY_ALIASES.get(str(value).strip(), default))


def normalize_task_id(value: str | None) -> str:
    """把 `1` / `t-1` / `T-0001` 统一成 `T-0001`；非法值返回空串。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.isdigit():
        return f"T-{int(raw):04d}"
    m = _ID_RE.match(raw)
    if m:
        return f"T-{int(m.group(1)):04d}"
    return ""


def label_status(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def label_priority(priority: str) -> str:
    return PRIORITY_LABELS.get(priority, priority)
