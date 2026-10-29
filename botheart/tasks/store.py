"""任务板存储：SQLite CRUD、认领/状态流转、Markdown 导入导出。"""
from __future__ import annotations

import asyncio
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from botheart.core.db import DB, dumps_json, loads_json
from botheart.logging import get_logger

from .markdown import parse_import_markdown, render_board
from .models import (
    OPEN_STATUSES,
    PRIORITY_NORMAL,
    STATUS_ALIASES,
    STATUS_CANCELLED,
    STATUS_CLAIMED,
    STATUS_DONE,
    STATUS_IN_PROGRESS,
    STATUS_TODO,
    STATUSES,
    TRANSITIONS,
    label_priority,
    label_status,
    normalize_priority,
    normalize_status,
    normalize_task_id,
)

log = get_logger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT UNIQUE,
  title TEXT NOT NULL,
  description TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'todo',
  priority TEXT NOT NULL DEFAULT 'normal',
  assignee_person_id TEXT DEFAULT '',
  assignee_name TEXT DEFAULT '',
  created_by TEXT DEFAULT '',
  created_by_name TEXT DEFAULT '',
  source TEXT DEFAULT '',
  source_message_id TEXT DEFAULT '',
  source_channel TEXT DEFAULT '',
  tags_json TEXT DEFAULT '[]',
  due_at REAL DEFAULT 0,
  external_url TEXT DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  completed_at REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS task_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  action TEXT NOT NULL,
  actor_id TEXT DEFAULT '',
  actor_name TEXT DEFAULT '',
  detail TEXT DEFAULT '',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, updated_at);
CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks(assignee_person_id, status);
CREATE INDEX IF NOT EXISTS idx_task_events_task ON task_events(task_id, seq);
"""

_DATE_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M", "%Y/%m/%d", "%Y-%m-%dT%H:%M")


def parse_due(value: str) -> tuple[float, str]:
    """把 YYYY-MM-DD / YYYY-MM-DD HH:MM 解析为时间戳；失败返回 (0, 错误文本)。"""
    raw = (value or "").strip()
    if not raw:
        return 0.0, ""
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).timestamp(), ""
        except ValueError:
            continue
    return 0.0, f"截止时间格式无法识别：{raw}（应为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM）"


def _split_tags(value: str) -> list[str]:
    return [t for t in re.split(r"[,，、;；\s]+", value or "") if t.strip()][:12]


def _row_to_task(row: dict[str, Any]) -> dict[str, Any]:
    task = dict(row)
    task["tags"] = loads_json(task.pop("tags_json", "[]"), []) or []
    return task


class TaskStore:
    """任务板存储。同一进程内共享一个实例（main 注入插件与 Web 层）。"""

    def __init__(self, db: DB, board_path: str | Path | None = None) -> None:
        self.db = db
        self.board_path = Path(board_path) if board_path else None
        self._write_lock = asyncio.Lock()

    async def init(self) -> None:
        await self.db.conn.executescript(_SCHEMA)
        await self.db.conn.commit()

    async def write_board(self) -> Path | None:
        """渲染并原子写入 Markdown 任务板。"""
        if self.board_path is None:
            return None
        async with self._write_lock:
            # 查询必须在锁内：否则并发变更时，先查到的旧快照可能最后落盘覆盖新内容。
            tasks = await self.list_tasks(limit=100000)
            text = render_board(tasks)
            self.board_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.board_path.with_name(self.board_path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self.board_path)
        return self.board_path

    async def _log_event(self, task_id: str, action: str, actor_id: str, actor_name: str, detail: str = "") -> None:
        await self.db.execute(
            "INSERT INTO task_events(task_id, action, actor_id, actor_name, detail, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (task_id, action, actor_id, actor_name, detail, time.time()),
        )

    async def _refresh(self) -> None:
        try:
            await self.write_board()
        except Exception:
            log.exception("任务板 Markdown 写入失败")

    # ---- 查询 ----

    async def get(self, task_id: str) -> dict[str, Any] | None:
        tid = normalize_task_id(task_id)
        if not tid:
            return None
        row = await self.db.query_one("SELECT * FROM tasks WHERE id=?", (tid,))
        return _row_to_task(row) if row else None

    async def list_tasks(
        self,
        status: str | list[str] | None = None,
        assignee_person_id: str | None = None,
        query_text: str = "",
        include_cancelled: bool = True,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            values = [status] if isinstance(status, str) else list(status)
            values = [normalize_status(v, default="") for v in values]
            values = [v for v in values if v]
            if values:
                clauses.append("status IN (" + ",".join("?" for _ in values) + ")")
                params.extend(values)
        if assignee_person_id:
            clauses.append("assignee_person_id=?")
            params.append(assignee_person_id)
        if query_text:
            clauses.append("(title LIKE ? OR description LIKE ? OR id LIKE ?)")
            like = f"%{query_text}%"
            params.extend([like, like, like])
        if not include_cancelled:
            clauses.append("status != ?")
            params.append(STATUS_CANCELLED)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT * FROM tasks" + where +
            " ORDER BY CASE status "
            "WHEN 'in_progress' THEN 0 WHEN 'claimed' THEN 1 WHEN 'todo' THEN 2 "
            "WHEN 'blocked' THEN 3 WHEN 'done' THEN 4 ELSE 5 END, "
            "CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, "
            "due_at=0, due_at, seq LIMIT ?"
        )
        params.append(max(1, min(int(limit), 100000)))
        rows = await self.db.query(sql, tuple(params))
        return [_row_to_task(r) for r in rows]

    async def stats(self) -> dict[str, Any]:
        rows = await self.db.query("SELECT status, COUNT(*) AS c FROM tasks GROUP BY status")
        counts = {s: 0 for s in STATUSES}
        for row in rows:
            if row["status"] in counts:
                counts[row["status"]] = int(row["c"])
        total = sum(counts.values())
        now = time.time()
        overdue_row = await self.db.query_one(
            "SELECT COUNT(*) AS c FROM tasks WHERE due_at>0 AND due_at<? "
            "AND status NOT IN (?, ?)",
            (now, STATUS_DONE, STATUS_CANCELLED),
        )
        return {
            "total": total,
            "counts": counts,
            "open": sum(counts[s] for s in OPEN_STATUSES),
            "unclaimed": counts[STATUS_TODO],
            "overdue": int(overdue_row["c"]) if overdue_row else 0,
        }

    async def events(self, task_id: str, limit: int = 50) -> list[dict[str, Any]]:
        tid = normalize_task_id(task_id)
        return await self.db.query(
            "SELECT * FROM task_events WHERE task_id=? ORDER BY seq DESC LIMIT ?",
            (tid, max(1, min(limit, 500))),
        )

    # ---- 认领人解析 ----

    async def resolve_assignee(self, value: str) -> tuple[str, str]:
        """把 `qq:123456` / person_id / 姓名解析为 (person_id, 显示名)。

        找不到绑定且值不像平台 ID 时，保留为仅姓名（person_id 为空），
        这类任务只有主人能改状态。
        """
        raw = (value or "").strip()
        if not raw:
            return "", ""
        if raw.startswith("person:"):
            pid = raw[7:].strip()
            row = await self.db.query_one("SELECT name FROM persons WHERE id=?", (pid,))
            return pid, (row["name"] if row else pid)
        if ":" in raw:
            platform, _, external = raw.partition(":")
            if platform and external:
                row = await self.db.query_one(
                    "SELECT person_id, name FROM bindings WHERE platform=? AND external_id=?",
                    (platform, external),
                )
                if row:
                    return row["person_id"], row["name"] or row["person_id"]
                return raw, raw
        row = await self.db.query_one("SELECT id, name FROM persons WHERE id=?", (raw,))
        if row:
            return row["id"], row["name"] or row["id"]
        row = await self.db.query_one("SELECT id, name FROM persons WHERE name=?", (raw,))
        if row:
            return row["id"], row["name"]
        row = await self.db.query_one(
            "SELECT person_id, name FROM bindings WHERE name=? LIMIT 1", (raw,)
        )
        if row:
            return row["person_id"], row["name"] or raw
        return "", raw

    # ---- 创建 / 修改 ----

    async def create(
        self,
        title: str,
        *,
        description: str = "",
        priority: str = PRIORITY_NORMAL,
        status: str = STATUS_TODO,
        assignee: str = "",
        created_by: str = "",
        created_by_name: str = "",
        source: str = "",
        source_message_id: str = "",
        source_channel: str = "",
        tags: list[str] | None = None,
        due_at: float = 0.0,
        external_url: str = "",
        task_id: str = "",
    ) -> dict[str, Any]:
        title = (title or "").strip()
        if not title:
            raise ValueError("任务标题不能为空")
        status_value = normalize_status(status, default=STATUS_TODO)
        priority_value = normalize_priority(priority, default=PRIORITY_NORMAL)
        assignee_id, assignee_name = await self.resolve_assignee(assignee)
        if assignee_id or assignee_name:
            if status_value == STATUS_TODO:
                status_value = STATUS_CLAIMED
        if status_value == STATUS_CLAIMED and not (assignee_id or assignee_name):
            raise ValueError("状态为已认领时必须填写认领人")

        requested_id = normalize_task_id(task_id) if task_id else ""
        if task_id and not requested_id:
            raise ValueError(f"任务编号格式不正确：{task_id}（应为 T-0001）")
        if requested_id and await self.get(requested_id):
            raise ValueError(f"任务编号已存在：{requested_id}")

        now = time.time()
        seq = await self.db.execute(
            "INSERT INTO tasks(id, title, description, status, priority, assignee_person_id, "
            "assignee_name, created_by, created_by_name, source, source_message_id, source_channel, "
            "tags_json, due_at, external_url, created_at, updated_at, completed_at) "
            "VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                title,
                description or "",
                status_value,
                priority_value,
                assignee_id,
                assignee_name,
                created_by,
                created_by_name,
                source,
                source_message_id,
                source_channel,
                dumps_json(tags or []),
                float(due_at or 0),
                external_url or "",
                now,
                now,
                now if status_value == STATUS_DONE else 0,
            ),
        )
        final_id = requested_id or f"T-{seq:04d}"
        await self.db.execute("UPDATE tasks SET id=? WHERE seq=?", (final_id, seq))
        await self._log_event(final_id, "create", created_by, created_by_name, title)
        await self._refresh()
        task = await self.get(final_id)
        if task is None:
            raise RuntimeError("任务创建后读取失败")
        return task

    async def claim(self, task_id: str, person_id: str, person_name: str) -> tuple[bool, str]:
        task = await self.get(task_id)
        if task is None:
            return False, f"找不到任务 {task_id}"
        if not person_id:
            return False, "无法识别你的身份，请先在面板绑定账号"
        if task["status"] in (STATUS_DONE, STATUS_CANCELLED):
            return False, f"任务 {task['id']} 已{label_status(task['status'])}，不能认领"
        if task["assignee_person_id"] == person_id:
            return True, f"任务 {task['id']} 已经在你名下（{label_status(task['status'])}）"
        if task["assignee_person_id"]:
            return False, f"任务 {task['id']} 已被 {task['assignee_name'] or task['assignee_person_id']} 认领"
        if task["assignee_name"]:
            return False, f"任务 {task['id']} 已指派给 {task['assignee_name']}，不能重复认领"
        now = time.time()
        changed = await self.db.execute_mod(
            "UPDATE tasks SET assignee_person_id=?, assignee_name=?, status=?, updated_at=? "
            "WHERE id=? AND (assignee_person_id IS NULL OR assignee_person_id='') "
            "AND (assignee_name IS NULL OR assignee_name='')",
            (person_id, person_name or person_id, STATUS_CLAIMED, now, task["id"]),
        )
        if not changed:
            current = await self.get(task["id"])
            who = current.get("assignee_name") if current else ""
            return False, f"任务 {task['id']} 刚刚被别人认领了{f'：{who}' if who else ''}"
        await self._log_event(task["id"], "claim", person_id, person_name, "认领任务")
        await self._refresh()
        return True, f"已认领 {task['id']}：{task['title']}（状态：已认领）"

    async def release(self, task_id: str, actor_id: str, actor_name: str, is_owner: bool = False) -> tuple[bool, str]:
        task = await self.get(task_id)
        if task is None:
            return False, f"找不到任务 {task_id}"
        if task["status"] in (STATUS_DONE, STATUS_CANCELLED):
            return False, f"任务 {task['id']} 已{label_status(task['status'])}，不能放弃"
        if not is_owner and task["assignee_person_id"] != actor_id:
            return False, "只有认领人或主人能放弃任务"
        await self.db.execute(
            "UPDATE tasks SET assignee_person_id='', assignee_name='', status=?, updated_at=? WHERE id=?",
            (STATUS_TODO, time.time(), task["id"]),
        )
        await self._log_event(task["id"], "release", actor_id, actor_name, "放弃认领")
        await self._refresh()
        return True, f"已放弃 {task['id']}，任务回到待认领"

    async def assign(self, task_id: str, assignee: str, actor_id: str, actor_name: str) -> tuple[bool, str]:
        task = await self.get(task_id)
        if task is None:
            return False, f"找不到任务 {task_id}"
        if task["status"] in (STATUS_DONE, STATUS_CANCELLED):
            return False, f"任务 {task['id']} 已{label_status(task['status'])}，不能改派"
        pid, name = await self.resolve_assignee(assignee)
        if not (pid or name):
            return False, "请提供认领人（qq:账号 / person_id / 姓名）"
        status = task["status"] if task["status"] not in (STATUS_TODO,) else STATUS_CLAIMED
        await self.db.execute(
            "UPDATE tasks SET assignee_person_id=?, assignee_name=?, status=?, updated_at=? WHERE id=?",
            (pid, name or pid, status, time.time(), task["id"]),
        )
        await self._log_event(task["id"], "assign", actor_id, actor_name, f"指派给 {name or pid}")
        await self._refresh()
        return True, f"已把 {task['id']} 指派给 {name or pid}"

    async def update_status(
        self,
        task_id: str,
        status: str,
        actor_id: str,
        actor_name: str,
        note: str = "",
        is_owner: bool = False,
    ) -> tuple[bool, str]:
        task = await self.get(task_id)
        if task is None:
            return False, f"找不到任务 {task_id}"
        target = normalize_status(status, default="")
        if not target:
            return False, f"未知状态：{status}（可用：待认领/已认领/进行中/阻塞/已完成/已取消）"
        current = task["status"]
        if target == current:
            return True, f"任务 {task['id']} 已经是「{label_status(target)}」"
        is_assignee = bool(actor_id) and task["assignee_person_id"] == actor_id
        if not is_owner and not is_assignee:
            return False, "只有认领人或主人能更新任务状态"
        if target == STATUS_CANCELLED and not is_owner:
            return False, "只有主人能取消任务"
        if current == STATUS_CANCELLED and not is_owner:
            return False, "只有主人能恢复已取消的任务"
        if not is_owner and target not in TRANSITIONS.get(current, set()):
            return False, f"不能从「{label_status(current)}」直接变为「{label_status(target)}」"
        if target == STATUS_CLAIMED and not (task["assignee_person_id"] or task["assignee_name"]):
            return False, "任务还没有认领人，不能标记为已认领"

        now = time.time()
        assignee_id = task["assignee_person_id"]
        assignee_name = task["assignee_name"]
        completed_at = task["completed_at"]
        if target == STATUS_TODO:
            assignee_id, assignee_name = "", ""
        if target == STATUS_DONE:
            completed_at = now
        elif current == STATUS_DONE and target != STATUS_DONE:
            completed_at = 0
        await self.db.execute(
            "UPDATE tasks SET status=?, assignee_person_id=?, assignee_name=?, updated_at=?, completed_at=? "
            "WHERE id=?",
            (target, assignee_id, assignee_name, now, completed_at, task["id"]),
        )
        detail = f"{label_status(current)} → {label_status(target)}"
        if note:
            detail += f"：{note}"
        await self._log_event(task["id"], "status", actor_id, actor_name, detail)
        await self._refresh()
        return True, f"任务 {task['id']} 已更新为「{label_status(target)}」"

    async def update_fields(
        self,
        task_id: str,
        fields: dict[str, Any],
        actor_id: str = "",
        actor_name: str = "",
        action: str = "import",
        detail: str = "导入更新",
    ) -> tuple[bool, str]:
        """按字段更新任务（管理导入 / 面板编辑；调用方负责权限校验）。"""
        task = await self.get(task_id)
        if task is None:
            return False, f"找不到任务 {task_id}"
        updates: dict[str, Any] = {}
        if "title" in fields and str(fields["title"]).strip():
            updates["title"] = str(fields["title"]).strip()
        if "description" in fields:
            updates["description"] = str(fields["description"] or "")
        if "priority" in fields:
            updates["priority"] = normalize_priority(str(fields["priority"]))
        if "tags" in fields:
            tags_value = fields["tags"]
            if isinstance(tags_value, list):
                tags = [str(tag).strip() for tag in tags_value if str(tag).strip()][:12]
            else:
                tags = _split_tags(str(tags_value or ""))
            updates["tags_json"] = dumps_json(tags)
        if "external_url" in fields:
            updates["external_url"] = str(fields["external_url"] or "")
        if "due_at" in fields:
            updates["due_at"] = float(fields["due_at"] or 0)
        if "assignee" in fields:
            pid, name = await self.resolve_assignee(str(fields["assignee"] or ""))
            updates["assignee_person_id"] = pid
            updates["assignee_name"] = name
            if not pid and not name:
                updates["status"] = STATUS_TODO
        if "status" in fields:
            target = normalize_status(str(fields["status"]), default="")
            if not target:
                return False, f"未知状态：{fields['status']}"
            updates["status"] = target
            if target == STATUS_DONE:
                updates["completed_at"] = time.time()
            elif task["status"] == STATUS_DONE:
                updates["completed_at"] = 0
            if target == STATUS_TODO:
                updates["assignee_person_id"] = ""
                updates["assignee_name"] = ""
        elif "assignee" in fields:
            if updates.get("assignee_person_id") or updates.get("assignee_name"):
                if task["status"] == STATUS_TODO:
                    updates["status"] = STATUS_CLAIMED
            elif task["status"] == STATUS_CLAIMED:
                updates["status"] = STATUS_TODO

        final_status = updates.get("status", task["status"])
        final_pid = updates.get("assignee_person_id", task["assignee_person_id"])
        final_name = updates.get("assignee_name", task["assignee_name"])
        if final_status == STATUS_CLAIMED and not (final_pid or final_name):
            return False, "状态为已认领时必须填写认领人"
        if final_status == STATUS_TODO:
            updates["assignee_person_id"] = ""
            updates["assignee_name"] = ""
        if not updates:
            return False, "没有可更新的字段"
        updates["updated_at"] = time.time()
        columns = ", ".join(f"{k}=?" for k in updates)
        await self.db.execute(
            f"UPDATE tasks SET {columns} WHERE id=?",
            tuple(updates.values()) + (task["id"],),
        )
        await self._log_event(task["id"], action, actor_id, actor_name, detail)
        await self._refresh()
        return True, f"已更新 {task['id']}"

    async def delete(self, task_id: str, actor_id: str = "", actor_name: str = "") -> tuple[bool, str]:
        task = await self.get(task_id)
        if task is None:
            return False, f"找不到任务 {task_id}"
        await self.db.execute("DELETE FROM tasks WHERE id=?", (task["id"],))
        await self._log_event(task["id"], "delete", actor_id, actor_name, task["title"])
        await self._refresh()
        return True, f"已删除任务 {task['id']}"

    # ---- 固定格式 Markdown 导入 ----

    async def import_markdown(
        self,
        text: str,
        actor_id: str = "",
        actor_name: str = "",
    ) -> dict[str, Any]:
        drafts, errors = parse_import_markdown(text)
        created: list[str] = []
        updated: list[str] = []
        for draft in drafts:
            title = (draft.get("title") or "").strip()
            fields = dict(draft.get("fields") or {})
            raw_id = (draft.get("id") or "").strip()
            if raw_id:
                tid = normalize_task_id(raw_id)
                if not tid:
                    errors.append(f"任务编号格式不正确：{raw_id}")
                    continue
            else:
                tid = ""

            # 截止时间先规范化
            if "due" in fields:
                due_ts, due_err = parse_due(str(fields.get("due") or ""))
                if due_err:
                    errors.append(due_err)
                fields["due_at"] = due_ts
                fields.pop("due", None)
            if "link" in fields:
                fields["external_url"] = fields.pop("link")
            if "tags" in fields:
                fields["tags"] = _split_tags(str(fields.get("tags") or ""))

            existing = await self.get(tid) if tid else None
            if existing is not None:
                if title:
                    fields["title"] = title
                ok, msg = await self.update_fields(tid, fields, actor_id, actor_name)
                if ok:
                    updated.append(tid)
                else:
                    errors.append(msg)
                continue
            try:
                task = await self.create(
                    title,
                    description=str(fields.get("description") or ""),
                    priority=str(fields.get("priority") or PRIORITY_NORMAL),
                    status=str(fields.get("status") or STATUS_TODO),
                    assignee=str(fields.get("assignee") or ""),
                    created_by=actor_id,
                    created_by_name=actor_name,
                    source="管理者导入",
                    tags=fields.get("tags") if isinstance(fields.get("tags"), list) else _split_tags(str(fields.get("tags") or "")),
                    due_at=float(fields.get("due_at") or 0),
                    external_url=str(fields.get("external_url") or ""),
                    task_id=tid,
                )
                created.append(task["id"])
            except ValueError as exc:
                errors.append(f"{title or raw_id}: {exc}")
        await self._refresh()
        return {"created": created, "updated": updated, "errors": errors}

    # ---- 展示辅助 ----

    @staticmethod
    def display_line(task: dict[str, Any]) -> str:
        assignee = task.get("assignee_name") or "—"
        return (
            f"{task['id']} [{label_status(task['status'])}] {task['title']}"
            f"（优先级:{label_priority(task.get('priority', 'normal'))}，认领人:{assignee}）"
        )
