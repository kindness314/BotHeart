"""人设修订：所有对 persona.yaml 的改动都留记录，非人工直改必须经人批准才落盘。

规则：
- 心（或任何脚本）只能 ``propose``：存成 ``pending``，人设文件不动；
- 人工 ``decide`` 为 ``approved`` 时才写文件；写之前核对文件仍是提议时的版本
  （``base_sha``），被别处改过就拒绝，避免覆盖未审阅的改动；
- 面板直接编辑（人工）走 ``record_applied``，同样留一条已生效记录；
- 记录保存完整 YAML，可追溯每一版说了什么。
"""
from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from pathlib import Path
from typing import Any

import yaml

from botheart.logging import get_logger
from botheart.schemas import PersonaCard

log = get_logger(__name__)

AUTHORS = {"admin", "heart", "import"}
DECISIONS = {"approved", "rejected"}
_FILE_LOCKS: dict[Path, asyncio.Lock] = {}


def persona_file_lock(path: Path) -> asyncio.Lock:
    """统一串行化同一人设文件的所有应用内写路径（审批落盘与面板直接编辑，P1-01）。"""
    return _FILE_LOCKS.setdefault(Path(path).resolve(), asyncio.Lock())


class PersonaRevisionConflict(ValueError):
    """revision 不匹配，或人设文件已不是提议时的版本。"""


def card_yaml(card: PersonaCard) -> str:
    """与 PersonaManager 写文件同一序列化方式，保证落盘内容与记录一致。"""
    return yaml.safe_dump(card.model_dump(), allow_unicode=True, sort_keys=False)


def parse_card(content: str) -> PersonaCard:
    """校验一份 YAML 人设卡；结构不合法直接抛 ValueError，不做任何修补。"""
    try:
        data = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise ValueError(f"人设 YAML 无法解析：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("人设 YAML 顶层必须是映射")
    try:
        return PersonaCard.model_validate(data)
    except Exception as exc:
        raise ValueError(f"人设字段不合法：{exc}") from exc


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).exists() else ""


class PersonaRevisionService:
    """人设修订的提议、审批与落盘。``manager`` 为 PersonaManager。"""

    def __init__(self, db: Any, manager: Any) -> None:
        self.db = db
        self.manager = manager

    def _assert_principles_unchanged(self, card: PersonaCard) -> None:
        current = self.manager.get()
        if list(card.principles) != list(current.principles):
            raise ValueError("人格根基（principles）为不可变层，不能通过修订流程修改")

    async def propose(self, *, content: str, author: str, note: str = "") -> dict:
        """登记一份待批准的人设；不碰人设文件。"""
        if author not in AUTHORS - {"import"}:
            raise ValueError(f"未知作者：{author}")
        card = parse_card(content)
        self._assert_principles_unchanged(card)
        normalized = card_yaml(card)
        return await self._insert(
            content=normalized,
            author=author,
            note=note,
            status="pending",
            base_sha=file_sha(self.manager.path),
        )

    async def record_applied(self, card: PersonaCard, *, author: str, note: str = "") -> dict:
        """记录一次已经由人工直接生效的修改（面板编辑）。"""
        return await self._insert(
            content=card_yaml(card),
            author=author,
            note=note,
            status="approved",
            base_sha="",
            decided=True,
        )

    async def import_history(self, *, content: str, note: str, created_at: float) -> dict:
        """把绕过审批产生的历史版本补登为 archived，只作追溯，不可再批准。"""
        return await self._insert(
            content=content,
            author="import",
            note=note,
            status="archived",
            base_sha="",
            created_at=created_at,
        )

    async def _check_committed(self, revision_id: str) -> str:
        """返回 'committed' / 'not_committed' / 'unknown'；外层取消等待收口，子任务自身取消立刻终止（P1-F01）。"""
        task = asyncio.create_task(self.get(revision_id))
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.done():
                    break
                continue
            except Exception:
                return "unknown"
        if task.cancelled():
            return "unknown"
        try:
            latest = task.result()
        except Exception:
            return "unknown"
        if latest is None:
            return "unknown"
        return "committed" if latest.get("status") == "approved" else "not_committed"

    async def decide(
        self, revision_id: str, *, status: str, note: str, expected_revision: int
    ) -> dict:
        """人工决定：串行化文件与数据库状态，先在写事务内锁定版本再原子落盘，失败则回滚文件与事务（#37）。"""
        if status not in DECISIONS:
            raise ValueError(f"未知决定：{status}")
        path = Path(self.manager.path)
        lock = persona_file_lock(path)
        async with lock:
            prev_bytes: bytes | None = None
            file_written = False
            written_sha = ""
            try:
                async with self.db.transaction():
                    row = await self.get(revision_id)
                    if row is None:
                        raise KeyError(revision_id)
                    if row["status"] != "pending":
                        raise PersonaRevisionConflict(f"修订已是 {row['status']}，不能再决定")
                    if int(row["revision"]) != int(expected_revision):
                        raise PersonaRevisionConflict(
                            f"修订已变更（期望 revision {expected_revision}，实际 {row['revision']}）"
                        )
                    card: PersonaCard | None = None
                    if status == "approved":
                        current = file_sha(path)
                        if row["base_sha"] and current != row["base_sha"]:
                            raise PersonaRevisionConflict("人设文件在提议之后被改过，需要基于当前版本重新提议")
                        card = parse_card(row["content"])
                        self._assert_principles_unchanged(card)
                        prev_bytes = path.read_bytes() if path.exists() else None
                    now = time.time()
                    changed = await self.db.execute_mod(
                        "UPDATE persona_revisions SET status = ?, decision_note = ?, revision = revision + 1,"
                        " decided_at = ?, updated_at = ? WHERE id = ? AND status = 'pending' AND revision = ?",
                        (status, note, now, now, revision_id, int(expected_revision)),
                    )
                    if changed == 0:
                        raise PersonaRevisionConflict("修订已被并发修改")
                    if status == "approved" and card is not None:
                        await self.manager.save(card)
                        file_written = True
                        written_sha = file_sha(path)
            except BaseException:
                if file_written:
                    # P1-R01：区分 committed / not_committed / unknown；仅在确定未提交且文件仍为本次写入版本时回滚
                    commit_state = await self._check_committed(revision_id)
                    if commit_state == "not_committed":
                        try:
                            if written_sha and file_sha(path) == written_sha:
                                if prev_bytes is not None:
                                    tmp = path.with_suffix(path.suffix + ".rollback.tmp")
                                    tmp.write_bytes(prev_bytes)
                                    tmp.replace(path)
                                elif path.exists():
                                    path.unlink()
                                if hasattr(self.manager, "_cache_key"):
                                    self.manager._cache_key = None
                                if hasattr(self.manager, "_cache_card"):
                                    self.manager._cache_card = None
                        except Exception:
                            log.exception("人设修订回滚文件失败: %s", path)
                raise
            log.info("人设修订 %s 已%s", revision_id, "批准并生效" if status == "approved" else "否决")
            result = await self.get(revision_id)
            assert result is not None
            return result

    async def get(self, revision_id: str) -> dict | None:
        return await self.db.query_one(
            "SELECT * FROM persona_revisions WHERE id = ?", (revision_id,)
        )

    async def list(self, *, status: str = "", limit: int = 20) -> list[dict]:
        capped = max(1, min(int(limit), 100))
        if status:
            return await self.db.query(
                "SELECT * FROM persona_revisions WHERE status = ?"
                " ORDER BY created_at DESC, id DESC LIMIT ?",
                (status, capped),
            )
        return await self.db.query(
            "SELECT * FROM persona_revisions ORDER BY created_at DESC, id DESC LIMIT ?",
            (capped,),
        )

    async def _insert(
        self,
        *,
        content: str,
        author: str,
        note: str,
        status: str,
        base_sha: str,
        decided: bool = False,
        created_at: float | None = None,
    ) -> dict:
        now = time.time()
        created = now if created_at is None else float(created_at)
        revision_id = uuid.uuid4().hex
        await self.db.execute(
            "INSERT INTO persona_revisions(id, content, content_sha, base_sha, author, note,"
            " status, decision_note, revision, decided_at, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,'',1,?,?,?)",
            (
                revision_id,
                content,
                _sha(content),
                base_sha,
                author,
                note.strip(),
                status,
                now if decided else None,
                created,
                now,
            ),
        )
        row = await self.get(revision_id)
        assert row is not None
        return row
