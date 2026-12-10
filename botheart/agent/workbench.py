"""工作续接与经过外部核验的方法库；不执行技能，也不修改人格。"""
from __future__ import annotations

import json
import math
import time
import uuid

from botheart.core.db import DB
from botheart.memory.experience import redact_secrets
from botheart.memory.scope import related_person_ids, resolve_sources, visible_channels

_STATUSES = {"open", "blocked", "done", "cancelled"}
_THREAD_FIELDS = {"title", "progress", "reason", "due_at", "contact_requested", "source_ids", "status"}
_SKILL_FIELDS = {"name", "description", "procedure", "pitfalls", "verification", "source_ids"}
_SCHEMAS = (
    """CREATE TABLE IF NOT EXISTS workbench_thread_versions (
        id TEXT NOT NULL, revision INTEGER NOT NULL, person_id TEXT NOT NULL,
        channel_key TEXT NOT NULL, title TEXT NOT NULL, progress TEXT NOT NULL,
        reason TEXT NOT NULL, status TEXT NOT NULL, due_at REAL,
        contact_requested INTEGER NOT NULL, notified_at REAL NOT NULL DEFAULT 0,
        source_ids TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
        event TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
        PRIMARY KEY(id, revision))""",
    "CREATE INDEX IF NOT EXISTS idx_workbench_threads_scope ON workbench_thread_versions(channel_key,person_id,id,revision)",
    """CREATE TABLE IF NOT EXISTS workbench_skill_versions (
        id TEXT NOT NULL, revision INTEGER NOT NULL, person_id TEXT NOT NULL,
        channel_key TEXT NOT NULL, name TEXT NOT NULL, description TEXT NOT NULL,
        procedure TEXT NOT NULL, pitfalls TEXT NOT NULL, verification TEXT NOT NULL,
        status TEXT NOT NULL, source_ids TEXT NOT NULL, evidence_ids TEXT NOT NULL,
        review TEXT NOT NULL, event TEXT NOT NULL, created_at REAL NOT NULL,
        updated_at REAL NOT NULL, PRIMARY KEY(id, revision))""",
    "CREATE INDEX IF NOT EXISTS idx_workbench_skills_scope ON workbench_skill_versions(channel_key,person_id,id,revision)",
)


def _text(value, field: str, maximum: int, required: bool = False) -> str:
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()):
        raise ValueError(f"{field}必须是{'非空' if required else ''}文本，最多 {maximum} 字")
    return redact_secrets(value.strip())


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False)


class WorkBench:
    def __init__(self, db: DB) -> None:
        self.db = db

    async def initialize(self) -> None:
        for statement in _SCHEMAS:
            await self.db.execute(statement)

    async def _scope(self, person_id: str, channel_key: str) -> tuple[list[str], list[str]]:
        if not person_id or not channel_key:
            raise ValueError("缺少可信的人物或会话范围")
        channels = await visible_channels(self.db, person_id, channel_key)
        parts = channel_key.split(":", 2)
        persons = [person_id]
        if len(parts) == 3 and parts[0] == "console":
            # 终端通道 id 为 console，身份 external_id 为 console_user；只保留本人物。
            return persons, [channel_key]
        if len(parts) == 3 and parts[1] == "private":
            binding = await self.db.query_one(
                "SELECT person_id FROM bindings WHERE platform=? AND external_id=?", (parts[0], parts[2]))
            if not binding or binding["person_id"] != person_id:
                return [], []
            persons = await related_person_ids(self.db, person_id)
        return persons, channels

    async def _rows(self, kind: str, person_id: str, channel_key: str, record_id: str = "", history: bool = False) -> list[dict]:
        if history and (not isinstance(record_id, str) or not record_id.strip()):
            raise ValueError("必须指明要读取历史的记录 ID")
        persons, channels = await self._scope(person_id, channel_key)
        if not persons or not channels:
            return []
        table = f"workbench_{kind}_versions"
        pm = ",".join("?" for _ in persons)
        cm = ",".join("?" for _ in channels)
        sql = f"SELECT v.* FROM {table} v WHERE v.person_id IN ({pm}) AND v.channel_key IN ({cm})"
        params = [*persons, *channels]
        if record_id:
            sql += " AND v.id=?"
            params.append(record_id)
        if not history:
            sql += f" AND v.revision=(SELECT MAX(h.revision) FROM {table} h WHERE h.id=v.id)"
        sql += " ORDER BY v.revision ASC" if history else " ORDER BY v.updated_at DESC,v.id ASC"
        rows = await self.db.query(sql, tuple(params))
        for row in rows:
            row["source_ids"] = json.loads(row["source_ids"])
            if kind == "skill":
                row["evidence_ids"] = json.loads(row["evidence_ids"])
                row["review"] = json.loads(row["review"])
            else:
                row["contact_requested"] = bool(row["contact_requested"])
                row["deleted"] = bool(row["deleted"])
        return rows

    async def _latest(self, kind: str, person_id: str, channel_key: str, record_id: str, revision: int | None = None) -> dict:
        if not isinstance(record_id, str) or not record_id.strip():
            raise ValueError("必须指明记录 ID")
        rows = await self._rows(kind, person_id, channel_key, record_id)
        if not rows or rows[0].get("deleted"):
            raise ValueError("记录不存在或不在本会话可见范围")
        row = rows[0]
        if revision is not None and (type(revision) is not int or row["revision"] != revision):
            raise ValueError("版本冲突：请先重新读取最新 revision")
        return row

    async def _sources(self, person_id: str, channel_key: str, source_ids: list[str]) -> list[str]:
        records = await resolve_sources(self.db, person_id, channel_key, source_ids)
        return [record["source_id"] for record in records]

    async def _visible(self, row: dict, person_id: str, channel_key: str) -> bool:
        try:
            await self._sources(person_id, channel_key, row["source_ids"])
        except ValueError:
            return False
        return True

    async def _append(self, kind: str, row: dict) -> None:
        saved = {key: value for key, value in row.items() if key not in {"verification_valid", "sources"}}
        for key in ("source_ids", "evidence_ids", "review"):
            if key in saved:
                saved[key] = _dump(saved[key])
        columns = ",".join(saved)
        marks = ",".join("?" for _ in saved)
        await self.db.execute(f"INSERT INTO workbench_{kind}_versions ({columns}) VALUES ({marks})", tuple(saved.values()))

    async def _check_thread(self, person_id: str, channel_key: str, row: dict) -> None:
        row["title"] = _text(row["title"], "标题", 200, True)
        row["progress"] = _text(row["progress"], "进度", 4000)
        row["reason"] = _text(row["reason"], "联系理由", 1000)
        if row["status"] not in _STATUSES:
            raise ValueError("状态必须是 open/blocked/done/cancelled")
        if type(row["contact_requested"]) is not bool:
            raise ValueError("contact_requested 必须是布尔值")
        due = row["due_at"]
        if due is not None and (type(due) not in (int, float) or not math.isfinite(due) or due < 0):
            raise ValueError("due_at 必须是非负有限 Unix 时间，或 null")
        if row["contact_requested"] and (due is None or not row["reason"]):
            raise ValueError("主动联系必须有 due_at 和具体 reason")
        row["source_ids"] = await self._sources(person_id, channel_key, row["source_ids"])

    async def create_thread(self, person_id: str, channel_key: str, *, title: str,
                            progress: str = "", reason: str = "", due_at: float | None = None,
                            contact_requested: bool = False, source_ids: list[str] | None = None,
                            status: str = "open") -> dict:
        now = time.time()
        async with self.db.transaction():
            persons, channels = await self._scope(person_id, channel_key)
            if not persons or not channels:
                raise ValueError("人物与会话不匹配")
            row = dict(id=uuid.uuid4().hex, revision=1, person_id=person_id, channel_key=channel_key,
                       title=title, progress=progress, reason=reason, status=status, due_at=due_at,
                       contact_requested=contact_requested, notified_at=0, source_ids=[] if source_ids is None else source_ids,
                       deleted=False, event="create", created_at=now, updated_at=now)
            await self._check_thread(person_id, channel_key, row)
            await self._append("thread", row)
        return row

    async def update_thread(self, person_id: str, channel_key: str, thread_id: str, revision: int, **changes) -> dict:
        if not changes or set(changes) - _THREAD_FIELDS:
            raise ValueError("请提供有效的工作字段")
        async with self.db.transaction():
            row = await self._latest("thread", person_id, channel_key, thread_id, revision)
            old_sources = set(row["source_ids"])
            row.update(changes)
            await self._check_thread(person_id, channel_key, row)
            if old_sources and not row["source_ids"]:
                raise ValueError("修订不能清空既有来源")
            row.update(revision=revision + 1, notified_at=0, event="update", updated_at=time.time())
            await self._append("thread", row)
        return row

    async def delete_thread(self, person_id: str, channel_key: str, thread_id: str, revision: int) -> dict:
        async with self.db.transaction():
            row = await self._latest("thread", person_id, channel_key, thread_id, revision)
            row.update(revision=revision + 1, deleted=True, status="cancelled", contact_requested=False,
                       event="delete", updated_at=time.time())
            await self._append("thread", row)
        return row

    async def mark_contacted(self, person_id: str, channel_key: str, thread_id: str, revision: int) -> dict:
        """只有发送器拿到真实送达回执后调用；模型工具不暴露此操作。"""
        async with self.db.transaction():
            row = await self._latest("thread", person_id, channel_key, thread_id, revision)
            if not await self._visible(row, person_id, channel_key):
                raise ValueError("联系来源已失效")
            now = time.time()
            row.update(revision=revision + 1, notified_at=now, event="contacted", updated_at=now)
            await self._append("thread", row)
        return row

    async def read_thread(self, person_id: str, channel_key: str, thread_id: str) -> dict:
        row = await self._latest("thread", person_id, channel_key, thread_id)
        if not await self._visible(row, person_id, channel_key):
            raise ValueError("记录来源已撤回、删除或不可见")
        return row

    async def list_threads(self, person_id: str, channel_key: str, status: str = "", limit: int = 30) -> list[dict]:
        if status and status not in _STATUSES:
            raise ValueError("工作状态无效")
        rows = await self._rows("thread", person_id, channel_key)
        result = []
        for row in rows:
            if not row["deleted"] and (not status or row["status"] == status) and await self._visible(row, person_id, channel_key):
                result.append(row)
                if len(result) >= max(1, min(limit, 100)):
                    break
        return result

    async def thread_history(self, person_id: str, channel_key: str, thread_id: str) -> list[dict]:
        rows = await self._rows("thread", person_id, channel_key, thread_id, history=True)
        return [row for row in rows if await self._visible(row, person_id, channel_key)]

    async def due_threads(self, person_id: str, channel_key: str, now: float) -> list[dict]:
        rows = await self._rows("thread", person_id, channel_key)
        result = []
        for row in rows:
            if (not row["deleted"] and row["status"] in {"open", "blocked"}
                    and row["contact_requested"] and not row["notified_at"]
                    and row["due_at"] is not None and row["due_at"] <= now
                    and await self._visible(row, person_id, channel_key)):
                result.append(row)
        return sorted(result, key=lambda row: (row["due_at"], row["id"]))

    async def _check_skill(self, person_id: str, channel_key: str, row: dict) -> None:
        for field, maximum in (("name", 100), ("description", 300), ("procedure", 8000), ("pitfalls", 4000), ("verification", 4000)):
            row[field] = _text(row[field], field, maximum, required=field != "pitfalls")
        row["source_ids"] = await self._sources(person_id, channel_key, row["source_ids"])

    async def propose(self, person_id: str, channel_key: str, *, name: str, description: str,
                      procedure: str, verification: str, pitfalls: str = "", source_ids: list[str] | None = None) -> dict:
        now = time.time()
        async with self.db.transaction():
            persons, channels = await self._scope(person_id, channel_key)
            if not persons or not channels:
                raise ValueError("人物与会话不匹配")
            row = dict(id=uuid.uuid4().hex, revision=1, person_id=person_id, channel_key=channel_key,
                       name=name, description=description, procedure=procedure, pitfalls=pitfalls,
                       verification=verification, status="candidate", source_ids=[] if source_ids is None else source_ids,
                       evidence_ids=[], review={}, event="propose", created_at=now, updated_at=now)
            await self._check_skill(person_id, channel_key, row)
            await self._append("skill", row)
        return await self._skill_view(row, person_id, channel_key)

    async def revise(self, person_id: str, channel_key: str, skill_id: str, revision: int, **changes) -> dict:
        if not changes or set(changes) - _SKILL_FIELDS:
            raise ValueError("请提供有效的技能字段")
        async with self.db.transaction():
            row = await self._latest("skill", person_id, channel_key, skill_id, revision)
            old_sources = set(row["source_ids"])
            row.update(changes)
            await self._check_skill(person_id, channel_key, row)
            if old_sources and not row["source_ids"]:
                raise ValueError("修订不能清空既有来源")
            row.update(revision=revision + 1, status="candidate", evidence_ids=[], review={},
                       event="revise", updated_at=time.time())
            await self._append("skill", row)
        return await self._skill_view(row, person_id, channel_key)

    async def _successful_evidence(self, person_id: str, channel_key: str, evidence_ids: list[str]) -> list[str]:
        ids = await self._sources(person_id, channel_key, evidence_ids)
        if not ids:
            raise ValueError("验证必须引用真实成功的工具经历")
        records = await resolve_sources(self.db, person_id, channel_key, ids)
        if not any(row["source_id"].startswith("experience:") and row["actor"] == "tool"
                   and row.get("outcome") == "succeeded" for row in records):
            raise ValueError("验证必须引用真实成功的工具经历；消息或自述不能代替")
        return ids

    async def validate(self, person_id: str, channel_key: str, skill_id: str, revision: int,
                       evidence_ids: list[str], review_verdict: dict) -> dict:
        """仅编排器在独立验证完成后调用；review_verdict 不能来自工具参数。

        外部 reviewer 必须实际读取当前 revision 与相同 evidence_ids 的内容，返回
        {verdict: passed|failed, evidence_ids: [...], reason: str,
         validator: independent:<reviewer identifier>}。本方法只做持久化与证据边界检查，
        不把独立检查伪装为本地字符串校验；模型工具只能请求编排器发起检查。
        """
        if (not isinstance(review_verdict, dict)
                or review_verdict.get("verdict") not in {"passed", "failed"}
                or not isinstance(review_verdict.get("validator"), str)
                or not review_verdict["validator"].startswith("independent:")
                or not review_verdict["validator"][len("independent:"):].strip()
                or review_verdict.get("evidence_ids") != evidence_ids):
            raise ValueError("必须由编排器提供绑定本次证据的独立验证结果")
        review = {"verdict": review_verdict["verdict"], "evidence_ids": evidence_ids,
                  "reason": _text(review_verdict.get("reason"), "验证说明", 4000, True),
                  "validator": _text(review_verdict["validator"], "独立验证器", 200, True),
                  "reviewed_revision": revision, "reviewed_at": time.time()}
        async with self.db.transaction():
            row = await self._latest("skill", person_id, channel_key, skill_id, revision)
            await self._check_skill(person_id, channel_key, row)
            ids = await self._successful_evidence(person_id, channel_key, evidence_ids)
            row.update(revision=revision + 1, status="verified" if review["verdict"] == "passed" else "candidate",
                       evidence_ids=ids, review=review, event="validate", updated_at=time.time())
            await self._append("skill", row)
        return await self._skill_view(row, person_id, channel_key)

    async def _skill_view(self, row: dict, person_id: str, channel_key: str) -> dict:
        view = dict(row)
        view["verification_valid"] = False
        view["sources"] = list(row["source_ids"])
        if row["status"] == "verified":
            try:
                await self._successful_evidence(person_id, channel_key, row["evidence_ids"])
                view["verification_valid"] = row["review"].get("verdict") == "passed"
            except ValueError:
                pass
            if not view["verification_valid"]:
                view.update(status="candidate", review={}, evidence_ids=[])
        elif row["evidence_ids"]:
            try:
                await self._sources(person_id, channel_key, row["evidence_ids"])
            except ValueError:
                view.update(review={}, evidence_ids=[])
        return view

    async def read_skill(self, person_id: str, channel_key: str, skill_id: str) -> dict:
        row = await self._latest("skill", person_id, channel_key, skill_id)
        if not await self._visible(row, person_id, channel_key):
            raise ValueError("技能来源已撤回、删除或不可见")
        return await self._skill_view(row, person_id, channel_key)

    async def list_skills(self, person_id: str, channel_key: str, limit: int = 30) -> list[dict]:
        result = []
        for row in await self._rows("skill", person_id, channel_key):
            if await self._visible(row, person_id, channel_key):
                view = await self._skill_view(row, person_id, channel_key)
                result.append({key: view[key] for key in ("id", "revision", "name", "description", "status", "verification_valid")})
                if len(result) >= max(1, min(limit, 100)):
                    break
        return result

    async def skill_history(self, person_id: str, channel_key: str, skill_id: str) -> list[dict]:
        result = []
        for row in await self._rows("skill", person_id, channel_key, skill_id, history=True):
            if await self._visible(row, person_id, channel_key):
                result.append(await self._skill_view(row, person_id, channel_key))
        return result

    async def turn_snapshot(self, person_id: str, channel_key: str) -> dict:
        """一次查询同时返回本轮工作上下文与 self_state 所需视图，避免每轮重复扫描 threads/skills。"""
        threads = [
            row for row in await self.list_threads(person_id, channel_key)
            if row["status"] in {"open", "blocked"}
        ]
        skills = await self.list_skills(person_id, channel_key)
        ctx_threads = threads[:5]
        ctx_skills = skills[:8]
        if not ctx_threads and not ctx_skills:
            context = ""
        else:
            lines = ["工作续接与方法索引（记录不是人格；候选方法尚未通过独立验证）："]
            for row in ctx_threads:
                lines.append(f"- 待续 {row['id']} r{row['revision']} [{row['status']}] "
                             f"{row['title'][:100]}；进度：{row['progress'][:120]}；理由：{row['reason'][:80]}")
            for row in ctx_skills:
                state = "已验证" if row["status"] == "verified" else "候选"
                lines.append(f"- 方法 {row['id']} r{row['revision']} [{state}] {row['name']}：{row['description']}")
            context = "\n".join(lines)
        return {
            "context": context,
            "pending_work": [{k: row[k] for k in ("id", "title", "status", "revision", "due_at")} for row in threads],
            "skills": skills,
        }

    async def context(self, person_id: str, channel_key: str) -> str:
        return (await self.turn_snapshot(person_id, channel_key))["context"]
