"""任务板的 Markdown 渲染与固定格式导入解析。

导入格式（管理者上传）::

    # 任务上传

    ## T-0001 修复登录问题
    - 状态: 待认领
    - 优先级: 高
    - 认领人: qq:123456
    - 截止: 2026-11-01
    - 标签: 后端, 安全
    - 链接: https://github.com/owner/repo/issues/1
    - 描述: 复现步骤……

    ## 新任务标题
    - 优先级: 低
    - 描述: 不带编号的条目会新建任务。

字段名支持中英文；`编号` 可写在二级标题里，也可写成 `- 编号: T-0001`。
"""
from __future__ import annotations

import re
from datetime import datetime

from .models import (
    PRIORITY_LABELS,
    STATUSES,
    STATUS_BLOCKED,
    STATUS_CANCELLED,
    STATUS_CLAIMED,
    STATUS_DONE,
    STATUS_IN_PROGRESS,
    STATUS_LABELS,
    STATUS_TODO,
    label_priority,
    label_status,
)

TEMPLATE_MD = """# 任务上传

> 固定格式：每个任务以 `##` 开头；`T-编号` 可省略（省略则新建），
> 带编号的条目会更新已有任务。字段每行一个 `- 键: 值`。
> 认领人可写 `qq:123456`、内部 person_id 或姓名；留空表示待认领。

## T-0001 修复登录问题
- 状态: 待认领
- 优先级: 高
- 认领人:
- 截止: 2026-11-01
- 标签: 后端, 安全
- 链接: https://github.com/owner/repo/issues/1
- 描述: 补充复现步骤、验收标准。

## 新任务标题（省略编号即新建）
- 状态: 待认领
- 优先级: 中
- 描述: 负责人上传后，群友可在 QQ 里认领。
"""

_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
_FIELD_RE = re.compile(r"^[-*]\s*([^:：]+?)\s*[:：]\s*(.*)$")
_ID_HEAD_RE = re.compile(r"^\[?(T-\d{1,9})\]?[\s:：\-—]*(.*)$", re.IGNORECASE)

_FIELD_ALIASES = {
    "编号": "id",
    "id": "id",
    "标题": "title",
    "title": "title",
    "描述": "description",
    "说明": "description",
    "description": "description",
    "状态": "status",
    "status": "status",
    "优先级": "priority",
    "priority": "priority",
    "认领人": "assignee",
    "负责人": "assignee",
    "assignee": "assignee",
    "owner": "assignee",
    "截止": "due",
    "截止时间": "due",
    "due": "due",
    "deadline": "due",
    "标签": "tags",
    "tags": "tags",
    "链接": "link",
    "来源": "link",
    "link": "link",
    "url": "link",
}

_FIELD_ORDER = ("id", "title", "description", "status", "priority", "assignee", "due", "tags", "link")


def _new_draft() -> dict:
    return {"id": "", "title": "", "fields": {}, "errors": []}


def _finish(draft: dict, drafts: list[dict], errors: list[str]) -> None:
    if not draft:
        return
    if draft.get("title"):
        drafts.append(draft)
    elif draft.get("fields") or draft.get("id"):
        errors.append(f"任务「{draft.get('id') or '未命名'}」缺少标题")
    for err in draft.get("errors", []):
        errors.append(err)


def parse_import_markdown(text: str) -> tuple[list[dict], list[str]]:
    """解析固定格式 Markdown，返回 (任务草稿, 错误列表)。

    草稿结构：``{"id": "T-0001" 或 "", "title": str, "fields": dict}``；
    ``fields`` 只包含文档里出现过的键（用于更新时只覆盖显式字段）。
    """
    drafts: list[dict] = []
    errors: list[str] = []
    current: dict | None = None
    in_description = False

    for lineno, raw in enumerate((text or "").splitlines(), 1):
        line = raw.rstrip()
        if not line.strip():
            in_description = False
            continue
        heading = _HEADING_RE.match(line.strip())
        if heading:
            _finish(current, drafts, errors)
            title_part = heading.group(1).strip()
            current = _new_draft()
            m = _ID_HEAD_RE.match(title_part)
            if m:
                current["id"] = m.group(1).upper()
                current["title"] = m.group(2).strip()
            else:
                current["title"] = title_part
            in_description = False
            continue
        if line.lstrip().startswith("#"):
            # 一级标题 / 注释型标题不参与解析
            continue
        if current is None:
            continue
        field = _FIELD_RE.match(line.strip())
        if field:
            key = _FIELD_ALIASES.get(field.group(1).strip().lower()) or _FIELD_ALIASES.get(field.group(1).strip())
            value = field.group(2).strip()
            if key is None:
                # 未知字段按描述补充，避免管理者自定义信息丢失
                desc = current["fields"].get("description", "")
                current["fields"]["description"] = (desc + "\n" + line.strip()).strip()
                in_description = True
                continue
            if key == "id":
                current["id"] = value.upper()
            elif key == "title":
                current["title"] = value
            elif key == "description":
                desc = current["fields"].get("description", "")
                current["fields"]["description"] = (desc + "\n" + value).strip()
            else:
                current["fields"][key] = value
            in_description = key == "description"
            continue
        # 缩进的续行并入描述
        if in_description and (raw.startswith(" ") or raw.startswith("\t")):
            desc = current["fields"].get("description", "")
            current["fields"]["description"] = (desc + "\n" + line.strip()).strip()
            continue
        # 未识别的行：作为描述补充，不中断导入
        desc = current["fields"].get("description", "")
        current["fields"]["description"] = (desc + "\n" + line.strip()).strip()
        in_description = True

    _finish(current, drafts, errors)
    if not drafts and not errors:
        errors.append("没有解析到任务：请用 `## 标题` 作为每个任务的起始行")
    return drafts, errors


def _fmt_time(ts: float | None) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return "—"


def _fmt_due(ts: float | None) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")
    except (OSError, ValueError, OverflowError):
        return "—"


def _clean(text: str | None, limit: int = 0) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    if limit and len(s) > limit:
        s = s[: limit - 1] + "…"
    return s


def render_board(tasks: list[dict], generated_at: datetime | None = None) -> str:
    """渲染 Markdown 任务板（概览 + 按状态分组 + checkbox）。"""
    now = generated_at or datetime.now()
    counts = {s: 0 for s in STATUSES}
    overdue = 0
    now_ts = now.timestamp()
    for task in tasks:
        status = task.get("status", STATUS_TODO)
        if status in counts:
            counts[status] += 1
        due = float(task.get("due_at") or 0)
        if due and due < now_ts and status in (STATUS_TODO, STATUS_CLAIMED, STATUS_IN_PROGRESS, STATUS_BLOCKED):
            overdue += 1

    lines = [
        "# 任务板",
        "",
        f"> 更新时间：{now.strftime('%Y-%m-%d %H:%M')} ｜ 共 {len(tasks)} 个任务"
        f" ｜ 待认领 {counts[STATUS_TODO]} ｜ 进行中 {counts[STATUS_IN_PROGRESS]}"
        f" ｜ 已完成 {counts[STATUS_DONE]} ｜ 逾期 {overdue}",
        "",
        "## 概览",
        "",
        "| 状态 | 数量 |",
        "| --- | ---: |",
    ]
    for status in STATUSES:
        lines.append(f"| {STATUS_LABELS[status]} | {counts[status]} |")
    lines.append("")

    sections = (
        (STATUS_TODO, "待认领"),
        (STATUS_CLAIMED, "已认领"),
        (STATUS_IN_PROGRESS, "进行中"),
        (STATUS_BLOCKED, "阻塞"),
        (STATUS_DONE, "已完成"),
        (STATUS_CANCELLED, "已取消"),
    )
    for status, title in sections:
        group = [t for t in tasks if t.get("status") == status]
        if not group and status in (STATUS_CANCELLED,):
            continue
        lines.append(f"## {title}（{len(group)}）")
        lines.append("")
        if not group:
            lines.append("_暂无任务_")
            lines.append("")
            continue
        for task in group:
            checked = "x" if status in (STATUS_DONE, STATUS_CANCELLED) else " "
            task_id = _clean(task.get("id") or f"#{task.get('seq', '')}", 20)
            title_text = _clean(task.get("title"), 120) or "未命名任务"
            lines.append(f"- [{checked}] **{task_id}** {title_text}")
            meta = [
                f"状态：{label_status(status)}",
                f"优先级：{label_priority(task.get('priority', 'normal'))}",
                f"认领人：{_clean(task.get('assignee_name'), 40) or '—'}",
                f"截止：{_fmt_due(task.get('due_at'))}",
            ]
            lines.append("  - " + " ｜ ".join(meta))
            tags = task.get("tags") or []
            extras = []
            if tags:
                extras.append("标签：" + "、".join(_clean(t, 20) for t in tags[:8]))
            if task.get("external_url"):
                extras.append("链接：" + _clean(task.get("external_url"), 200))
            if task.get("source"):
                extras.append("来源：" + _clean(task.get("source"), 80))
            if extras:
                lines.append("  - " + " ｜ ".join(extras))
            desc = _clean(task.get("description"), 160)
            if desc:
                lines.append(f"  - 描述：{desc}")
            if status in (STATUS_DONE, STATUS_CANCELLED) and task.get("completed_at"):
                lines.append(f"  - 完成时间：{_fmt_time(task.get('completed_at'))}")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("_由 BotHeart 任务板自动生成；认领与状态变更请使用 QQ 命令或管理面板。_")
    lines.append("")
    return "\n".join(lines)
