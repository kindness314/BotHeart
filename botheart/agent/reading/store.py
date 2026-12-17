"""阅读存储：作品、笔记、观点、张力、候选倾向、评审记录及其事件。

边界：
- 只读写阅读相关表（含段落完成记录），
  不碰人格文件、成长表与记忆表。
- 候选状态只能经 `ReadingStore.transition` 迁移；迁移必须带 revision（乐观并发），
  成功与失败都留事件，便于事后解释「这条倾向为什么被拒绝/退役」。
- 只存数据，不做 LLM 调用与 prompt 组装。
"""
from __future__ import annotations

import json
import math
import re
import time
import unicodedata
import uuid
from collections.abc import Sequence
from typing import Any

import aiosqlite

from botheart.agent.growth import MAX_PAGE_ITEMS, PAGE_DEFAULT
from botheart.agent.reading.catalog import CatalogWork
from botheart.agent.reading.schemas import (
    CandidateDraft,
    CandidateReview,
    CandidateStatus,
    PersonaCandidate,
    ReviewDraft,
    ReviewVerdict,
    TensionDraft,
    ViewpointDraft,
)
from botheart.core.db import DB

_WHITESPACE = re.compile(r"\s+")
# 标点/符号（中文标点也落在 \W 里）：归一化时去掉，只留文字与数字
_NON_WORD = re.compile(r"[\W_]+", re.UNICODE)

_STATUS_CANDIDATE = CandidateStatus.CANDIDATE
_STATUS_OBSERVING = CandidateStatus.OBSERVING
_STATUS_ADOPTED = CandidateStatus.ADOPTED
_STATUS_REJECTED = CandidateStatus.REJECTED
_STATUS_RETIRED = CandidateStatus.RETIRED

# 允许的状态迁移：其余一律拒绝（不隐式回退，也不允许跨越审查直接生效）
_ALLOWED_TRANSITIONS: dict[CandidateStatus, frozenset[CandidateStatus]] = {
    _STATUS_CANDIDATE: frozenset({_STATUS_OBSERVING, _STATUS_REJECTED}),
    _STATUS_OBSERVING: frozenset({_STATUS_ADOPTED, _STATUS_REJECTED}),
    _STATUS_ADOPTED: frozenset({_STATUS_RETIRED}),
    _STATUS_REJECTED: frozenset(),
    _STATUS_RETIRED: frozenset(),
}


class ReflectionConflict(ValueError):
    """人工决定时 revision 不匹配：违背乐观并发。"""


class CandidateNotFound(LookupError):
    """候选倾向不存在。"""

    def __init__(self, candidate_id: str) -> None:
        self.candidate_id = candidate_id
        super().__init__(f"候选倾向不存在：{candidate_id}")


class CandidateRevisionConflict(Exception):
    """乐观并发冲突：候选已被其他操作改动，旧结果不能覆盖新状态。"""

    def __init__(
        self, candidate_id: str, expected_revision: int, actual_revision: int | None
    ) -> None:
        self.candidate_id = candidate_id
        self.expected_revision = int(expected_revision)
        self.actual_revision = None if actual_revision is None else int(actual_revision)
        super().__init__(
            f"候选倾向 {candidate_id} 的 revision 已变为 {self.actual_revision}"
            f"（期望 {self.expected_revision}）"
        )


class InvalidCursorError(ValueError):
    """分页游标格式非法（接口层转 400）。

    单独成类是为了让「客户端给了坏游标」与「库里读出坏行」不再共用同一个
    ``except ValueError``：前者是请求错误（400），后者是数据/代码故障，不能伪装成
    客户端错误。继承 ``ValueError`` 只为兼容既有调用方与测试的捕获口径。
    """


class CandidateTransitionError(ValueError):
    """非法状态迁移：只在明确的合法路径上改状态。"""

    def __init__(self, candidate_id: str, from_status: CandidateStatus, to_status: CandidateStatus):
        self.candidate_id = candidate_id
        self.from_status = from_status
        self.to_status = to_status
        super().__init__(
            f"候选倾向 {candidate_id} 不能从 {from_status.value} 迁移到 {to_status.value}"
        )


class CandidateDuplicateError(ValueError):
    """同一条内容（归一化后）已有候选，不重复建条目。"""

    def __init__(self, content_key: str) -> None:
        self.content_key = content_key
        super().__init__(f"候选倾向内容重复：{content_key}")


def _content_key(text: str) -> str:
    """内容归一化：去掉空白与标点、统一全半角并小写，使同一句话只有一个键。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    stripped = _NON_WORD.sub("", _WHITESPACE.sub("", normalized))
    return stripped.casefold()


def _loads_list(text: str | None) -> list[str]:
    """读取 JSON 文本形式的字符串列表；空串/坏数据退化为空列表。"""
    if not text:
        return []
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _dumps_list(items: list[str]) -> str:
    return json.dumps([str(item) for item in items], ensure_ascii=False)


def _encode_keyset_cursor(created_at: float, item_id: str) -> str:
    """列表分页游标：`{created_at!r}:{id}`（与成长侧同族格式，候选与评审共用）。

    排序键是 `(created_at, id)`，游标只带这两列：状态迁移只改 `updated_at`/
    `revision`，所以翻页中途采纳/拒绝一条不会让游标指向的边界移动。
    `repr(float)` 无损：`time.time()` 是 7 位小数的双精度值，定点格式化会改写
    数值，游标一旦偏大/偏小，下一页的 `created_at < 游标` 就会漏行或重复命中。
    """
    return f"{float(created_at)!r}:{item_id}"


def _decode_keyset_cursor(cursor: str) -> tuple[float, str]:
    """解析列表游标；格式非法抛 `InvalidCursorError`（接口层转 400，不静默从头开始）。

    `nan` / `inf` 同样按非法处理：NaN 的任何比较都为假（每页都空），
    `inf` 会让 `created_at < 游标` 恒真（退化成从头开始），都是静默的错误语义。
    """
    created, _, item_id = str(cursor).partition(":")
    try:
        created_at = float(created)
    except ValueError as exc:
        raise InvalidCursorError(f"游标无效：created_at 不是数值（{cursor!r}）") from exc
    if not math.isfinite(created_at) or not item_id:
        raise InvalidCursorError(f"游标无效：需要有限 created_at 与非空 id（{cursor!r}）")
    return created_at, item_id


def _candidate_from_row(row: dict[str, Any]) -> PersonaCandidate:
    return PersonaCandidate(
        id=row["id"],
        content=row["content"],
        boundary=row["boundary"] or "",
        counterexample=row["counterexample"] or "",
        support_works=_loads_list(row["support_works"]),
        support_viewpoints=_loads_list(row["support_viewpoints"]),
        status=CandidateStatus(row["status"]),
        revision=int(row["revision"]),
        retired_reason=row["retired_reason"] or "",
        rejected_reason=row["rejected_reason"] or "",
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _review_from_row(row: dict[str, Any]) -> CandidateReview:
    """评审行转模型；``candidate_id`` 为 NULL 时读出 ``None``（语义拒绝没有候选）。

    ``failure_kind`` 原样读出：空串是模型真实结论，非空是执行失败类别，
    上层据此区分两条信息，不解析中文理由。
    """
    return CandidateReview(
        id=row["id"],
        candidate_id=row["candidate_id"] or None,
        verdict=ReviewVerdict(row["verdict"]),
        reason=row["reason"] or "",
        failure_kind=row["failure_kind"] or "",
        content=row["content"] or "",
        created_at=float(row["created_at"]),
    )


class ReadingStore:
    """阅读表的读写入口；候选状态机只在这里实现。"""

    def __init__(self, db: DB) -> None:
        self.db = db

    async def get_segment_hash(self, work_id: str, segment_id: str) -> str | None:
        row = await self.db.query_one(
            "SELECT content_hash FROM reading_ingest_segments WHERE work_id=? AND segment_id=?",
            (work_id, segment_id),
        )
        return row["content_hash"] if row else None

    async def bind_segment(self, work_id: str, segment_id: str, content_hash: str) -> None:
        await self.db.execute(
            "INSERT OR IGNORE INTO reading_ingest_segments(work_id, segment_id, content_hash)"
            " VALUES(?,?,?)", (work_id, segment_id, content_hash),
        )

    async def get_ingested_chunk(self, work_id: str, text_hash: str) -> dict | None:
        row = await self.db.query_one(
            "SELECT result FROM reading_ingested_chunks WHERE work_id=? AND text_hash=?",
            (work_id, text_hash),
        )
        return json.loads(row["result"]) if row else None

    async def save_ingested_chunk(self, work_id: str, text_hash: str, result: dict) -> None:
        """仅在与本段业务写入相同的事务中调用。"""
        await self.db.execute(
            "INSERT INTO reading_ingested_chunks(work_id, text_hash, result, created_at)"
            " VALUES(?,?,?,?)",
            (work_id, text_hash, json.dumps(result, ensure_ascii=False), time.time()),
        )

    # ---------------------------------------------------------------- 作品
    async def upsert_work(self, work: CatalogWork, *, status: str = "planned") -> None:
        """按 id 写入/更新作品；重复导入同一书目保持单行。

        状态只升不降：已 ``reading`` 的作品再次按 ``planned`` 导入时保持 ``reading``，
        未读的作品可升级为 ``reading``；不引入第三种状态。
        """
        now = time.time()
        await self.db.execute(
            "INSERT INTO reading_works"
            "(id, title, author, kind, tags, risk, text_source, status, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET"
            " title=excluded.title, author=excluded.author, kind=excluded.kind,"
            " tags=excluded.tags, risk=excluded.risk, text_source=excluded.text_source,"
            " status=CASE WHEN reading_works.status='reading' OR excluded.status='reading'"
            " THEN 'reading' ELSE excluded.status END,"
            " updated_at=excluded.updated_at",
            (
                work.id,
                work.title,
                work.author,
                work.kind,
                _dumps_list(list(work.tags)),
                work.risk,
                work.text,
                status,
                now,
                now,
            ),
        )

    async def get_work(self, work_id: str) -> dict | None:
        row = await self.db.query_one("SELECT * FROM reading_works WHERE id=?", (work_id,))
        return _work_from_row(row) if row else None

    async def list_works(self) -> list[dict]:
        rows = await self.db.query(
            "SELECT * FROM reading_works ORDER BY created_at ASC, id ASC"
        )
        return [_work_from_row(row) for row in rows]

    # ---------------------------------------------------------------- 笔记
    async def save_note(
        self,
        work_id: str,
        *,
        core_conflict: str,
        setting: str,
        conclusion: str,
        open_questions: list[str],
    ) -> None:
        """按作品保存阅读笔记（每部作品一行，重复保存覆盖内容）。"""
        await self.db.execute(
            "INSERT INTO reading_work_notes"
            "(work_id, core_conflict, setting, conclusion, open_questions, created_at)"
            " VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(work_id) DO UPDATE SET"
            " core_conflict=excluded.core_conflict, setting=excluded.setting,"
            " conclusion=excluded.conclusion, open_questions=excluded.open_questions",
            (
                work_id,
                core_conflict or "",
                setting or "",
                conclusion or "",
                _dumps_list(open_questions),
                time.time(),
            ),
        )

    async def get_note(self, work_id: str) -> dict | None:
        row = await self.db.query_one(
            "SELECT * FROM reading_work_notes WHERE work_id=?", (work_id,)
        )
        if row is None:
            return None
        note = dict(row)
        note["open_questions"] = _loads_list(note.get("open_questions"))
        return note

    # ---------------------------------------------------------------- 观点
    async def add_viewpoints(self, work_id: str, drafts: list[ViewpointDraft]) -> list[str]:
        """批量写入观点，返回生成的 id（与入参同序）。"""
        now = time.time()
        ids: list[str] = []
        rows: list[tuple] = []
        for draft in drafts:
            viewpoint_id = uuid.uuid4().hex
            ids.append(viewpoint_id)
            rows.append(
                (
                    viewpoint_id,
                    work_id,
                    draft.claim,
                    draft.source.value,
                    draft.speaker,
                    draft.context,
                    now,
                )
            )
        if rows:
            await self.db.execute_many(
                "INSERT INTO reading_viewpoints"
                "(id, work_id, claim, source, speaker, context, created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                rows,
            )
        return ids

    async def list_viewpoints(
        self, work_id: str | None = None, limit: int | None = None
    ) -> list[dict]:
        """列出观点；``limit`` 非空时只取最近 N 条（按写入时间倒序）。"""
        clauses: list[str] = []
        params: list[Any] = []
        if work_id:
            clauses.append("work_id=?")
            params.append(work_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        if limit is not None:
            # 证据集要的是「最近」而不是「最早」：上限生效时按倒序取，避免上下文超限
            rows = await self.db.query(
                f"SELECT * FROM reading_viewpoints{where}"
                " ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (*params, max(1, int(limit))),
            )
        else:
            rows = await self.db.query(
                f"SELECT * FROM reading_viewpoints{where}"
                " ORDER BY created_at ASC, rowid ASC",
                tuple(params),
            )
        return rows

    async def get_viewpoints(self, ids: Sequence[str]) -> list[dict]:
        """按 id 批量读观点：返回库中真实行，缺失的 id 不产生行也不报错。

        返回顺序与入参一致（重复 id 只取一次），缺失 id 由调用方按入参做差集得出，
        这样面板能明确区分「引用失效」与「内容为空」，不用模型文案补位。
        """
        wanted = list(dict.fromkeys(ids))
        if not wanted:
            return []
        rows = await self.db.query(
            "SELECT * FROM reading_viewpoints"
            f" WHERE id IN ({','.join('?' * len(wanted))})",
            tuple(wanted),
        )
        rank = {viewpoint_id: position for position, viewpoint_id in enumerate(wanted)}
        rows.sort(key=lambda row: rank[row["id"]])
        return rows

    async def resolve_evidence(self, ids: Sequence[str]) -> dict:
        """把候选里的证据 id 解析成带类型与来源标注的条目。

        历史数据把观点 id 与张力 id 混存在同一字段里，且库里**没有逐条来源记录**，
        因此这里只做保守判定：

        - 类型：先查观点表，再查张力表，都没有记 ``missing``；
        - 来源：作品只有摘要段（``meta:*``）时记 ``summary``；作品有原文段时仍记
          ``unknown``——逐条观点无法证明来自哪一段，不能把作品级事实说成条目级事实。

        返回 ``{"items": [...], "missing": [...], "counts": {"viewpoint": n, "tension": n,
        "missing": n}}``；顺序与入参一致，重复 id 只取一次。
        """
        wanted = list(dict.fromkeys(ids))
        if not wanted:
            return {"items": [], "missing": [], "counts": {"viewpoint": 0, "tension": 0, "missing": 0}}
        marks = ",".join("?" * len(wanted))
        viewpoints = await self.db.query(
            f"SELECT id, work_id, claim FROM reading_viewpoints WHERE id IN ({marks})",
            tuple(wanted),
        )
        tensions = await self.db.query(
            f"SELECT id, work_id, viewpoint_a, viewpoint_b FROM reading_tensions WHERE id IN ({marks})",
            tuple(wanted),
        )
        by_viewpoint = {row["id"]: row for row in viewpoints}
        by_tension = {row["id"]: row for row in tensions}

        summary_works = await self.works_with_meta_segments()
        full_works = await self.works_with_full_text()

        items: list[dict] = []
        missing: list[str] = []
        counts = {"viewpoint": 0, "tension": 0, "missing": 0}
        for evidence_id in wanted:
            viewpoint = by_viewpoint.get(evidence_id)
            tension = by_tension.get(evidence_id)
            if viewpoint is not None:
                work_id = viewpoint["work_id"]
                items.append(
                    {
                        "id": evidence_id,
                        "kind": "viewpoint",
                        "work_id": work_id,
                        "text": viewpoint["claim"],
                        "provenance": self._provenance(work_id, summary_works, full_works),
                    }
                )
                counts["viewpoint"] += 1
            elif tension is not None:
                work_id = tension["work_id"]
                items.append(
                    {
                        "id": evidence_id,
                        "kind": "tension",
                        "work_id": work_id,
                        "text": f"{tension['viewpoint_a']} || {tension['viewpoint_b']}",
                        "provenance": self._provenance(work_id, summary_works, full_works),
                    }
                )
                counts["tension"] += 1
            else:
                items.append(
                    {
                        "id": evidence_id,
                        "kind": "missing",
                        "work_id": "",
                        "text": "",
                        "provenance": "unknown",
                    }
                )
                missing.append(evidence_id)
                counts["missing"] += 1
        return {"items": items, "missing": missing, "counts": counts}

    @staticmethod
    def _provenance(work_id: str, summary_works: set[str], full_works: set[str]) -> str:
        if work_id in summary_works and work_id not in full_works:
            return "summary"
        return "unknown"

    async def works_with_full_text(self) -> set[str]:
        """返回拥有非摘要证据的作品：段前缀不是 ``meta`` 的作品。

        归纳候选只接受有原文的作品作支撑，摘要片段（``meta:*``）只能当旁证。
        """
        rows = await self.db.query(
            "SELECT DISTINCT work_id FROM reading_ingest_segments"
            " WHERE substr(segment_id, 1, instr(segment_id, ':') - 1) <> 'meta'"
        )
        return {row["work_id"] for row in rows}

    async def works_with_meta_segments(self) -> set[str]:
        """有摘要片段（``meta:*``）的作品。"""
        rows = await self.db.query(
            "SELECT DISTINCT work_id FROM reading_ingest_segments"
            " WHERE substr(segment_id, 1, instr(segment_id, ':') - 1) = 'meta'"
        )
        return {row["work_id"] for row in rows}

    async def works_with_few_viewpoints(self, minimum: int = 5) -> set[str]:
        """干净观点数少于 ``minimum`` 的作品：不足以支撑归纳，只当旁证。"""
        try:
            rows = await self.db.query(
                "SELECT work_id FROM reading_viewpoints"
                " WHERE id NOT IN (SELECT viewpoint_id FROM reading_paratext)"
                " GROUP BY work_id HAVING COUNT(*) < ?",
                (int(minimum),),
            )
        except Exception:
            # 没有体例标记表时退化为按全部观点计数，语义略宽但不会让归纳整体失败
            rows = await self.db.query(
                "SELECT work_id FROM reading_viewpoints GROUP BY work_id HAVING COUNT(*) < ?",
                (int(minimum),),
            )
        return {row["work_id"] for row in rows}

    async def paratext_ids(self) -> set[str]:
        """已标记为书籍体例类（序言/目录/版权/版本说明）的观点 id。"""
        try:
            rows = await self.db.query("SELECT viewpoint_id FROM reading_paratext")
        except Exception:
            return set()
        return {row["viewpoint_id"] for row in rows}

    async def works_with_viewpoints(self) -> set[str]:
        """返回库里已有观点的全部作品。"""
        rows = await self.db.query("SELECT DISTINCT work_id FROM reading_viewpoints")
        return {row["work_id"] for row in rows}

    async def evidence_tensions(
        self,
        *,
        work_ids: Sequence[str] | None,
        limit: int,
        exclude_works: Sequence[str] = (),
    ) -> list[dict]:
        """按作品轮询取张力卡，供「两难中倾向哪边」的归纳使用。"""
        cap = max(0, int(limit))
        if cap == 0:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if work_ids is not None:
            requested = list(dict.fromkeys(work_ids or []))
            if not requested:
                return []
            clauses.append(f"work_id IN ({','.join('?' * len(requested))})")
            params.extend(requested)
        excluded = list(dict.fromkeys(exclude_works or []))
        if excluded:
            clauses.append(f"work_id NOT IN ({','.join('?' * len(excluded))})")
            params.extend(excluded)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return await self.db.query(
            "WITH ranked AS ("
            " SELECT rowid AS rid, id, work_id, viewpoint_a, viewpoint_b, nature, handling, created_at,"
            " ROW_NUMBER() OVER (PARTITION BY work_id ORDER BY created_at DESC, rowid DESC) AS rk,"
            " MAX(created_at) OVER (PARTITION BY work_id) AS work_latest"
            f" FROM reading_tensions{where}"
            ") SELECT id, work_id, viewpoint_a, viewpoint_b, nature, handling FROM ranked"
            " ORDER BY rk ASC, work_latest DESC, work_id ASC, rid DESC LIMIT ?",
            (*params, cap),
        )

    async def evidence_viewpoints(
        self,
        *,
        work_ids: Sequence[str] | None,
        limit: int,
        coverage: dict[str, int] | None = None,
        exclude_works: Sequence[str] = (),
    ) -> list[dict]:
        """按作品轮询取证据观点：总数不超过 ``limit``，且尽量每部作品都有代表。

        ``work_ids=None`` 表示全量作品；给定则只看这些作品（不存在的作品不产生行，也不报错），
        显式给出的空范围不产生任何行（``None`` 与 ``[]`` 语义不同，调用方自己决定）。

        取样语义：每部作品内部按 ``created_at DESC, rowid DESC`` 排名（``rk``），第 1 轮每部取
        最新 1 条、第 2 轮取第 2 新……按轮次排序后取前 ``limit`` 条，``LIMIT`` 是唯一上界；
        同轮内按该作品最新观点的 ``created_at DESC`` 排序，让最近的阅读先入选。作品数超过
        ``limit`` 时，只有最近 ``limit`` 部作品能入选（第 1 轮就被截断）；分布不均时观点少的
        作品先耗尽，剩余额度都归观点多的作品（不按每部配额硬切）。

        排名与截断都在 SQL 层完成：调用方拿到的是已经截断的结果，不会把全表拉进 Python 再
        切片。

        ``coverage`` 是可选出参：传入 dict 时写入 ``{"works": 范围内确有观点的作品数}``
        （``COUNT(DISTINCT work_id)``，行来自与取样同一范围的表）。它只表示「这一轮库里
        有多少部作品可取样」：显式传入却没有任何观点的作品、以及目录里不存在的 id 都**不**
        计入。因此调用方不能拿自己请求的 id 个数直接相减当作未覆盖作品数——那会把「请求了
        但没读过」误记成「被上限截掉」。只有「该数 > 返回行的去重作品数」时，差额才是被
        ``limit`` 挡在外面的作品数。
        """
        cap = max(0, int(limit))
        if cap == 0:
            return []
        requested = list(dict.fromkeys(work_ids or []))
        clauses: list[str] = []
        params: list[Any] = []
        if work_ids is not None:
            if not requested:
                # 显式给了空范围：没有作品可查，也不必发全表查询
                if coverage is not None:
                    coverage["works"] = 0
                return []
            clauses.append(f"work_id IN ({','.join('?' * len(requested))})")
            params.extend(requested)
        excluded = list(dict.fromkeys(exclude_works or []))
        if excluded:
            clauses.append(f"work_id NOT IN ({','.join('?' * len(excluded))})")
            params.extend(excluded)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""

        counted = await self.db.query_one(
            f"SELECT COUNT(DISTINCT work_id) AS n FROM reading_viewpoints{where}",
            tuple(params),
        )
        works_with_viewpoints = int(counted["n"]) if counted else 0
        if coverage is not None:
            coverage["works"] = works_with_viewpoints
        if works_with_viewpoints == 0:
            return []

        rows = await self.db.query(
            "WITH ranked AS ("
            " SELECT rowid AS rid, id, work_id, claim, source, speaker, context, created_at,"
            " ROW_NUMBER() OVER (PARTITION BY work_id ORDER BY created_at DESC, rowid DESC) AS rk,"
            " MAX(created_at) OVER (PARTITION BY work_id) AS work_latest"
            f" FROM reading_viewpoints{where}"
            ") SELECT id, work_id, claim, source, speaker, context, created_at FROM ranked"
            " ORDER BY rk ASC, work_latest DESC, work_id ASC, created_at DESC, rid DESC"
            " LIMIT ?",
            (*params, cap),
        )
        return rows

    # ---------------------------------------------------------------- 张力
    async def add_tension(self, work_id: str, draft: TensionDraft) -> str:
        tension_id = uuid.uuid4().hex
        await self.db.execute(
            "INSERT INTO reading_tensions"
            "(id, work_id, viewpoint_a, viewpoint_b, nature, handling, created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (
                tension_id,
                work_id,
                draft.viewpoint_a,
                draft.viewpoint_b,
                draft.nature,
                draft.handling,
                time.time(),
            ),
        )
        return tension_id

    async def list_tensions(self, work_id: str | None = None) -> list[dict]:
        if work_id:
            rows = await self.db.query(
                "SELECT * FROM reading_tensions WHERE work_id=?"
                " ORDER BY created_at ASC, rowid ASC",
                (work_id,),
            )
        else:
            rows = await self.db.query(
                "SELECT * FROM reading_tensions ORDER BY created_at ASC, rowid ASC"
            )
        return rows

    # ---------------------------------------------------------------- 候选
    async def add_candidate(self, draft: CandidateDraft) -> PersonaCandidate:
        """写入一条 candidate 状态的新倾向，并记 created 事件。"""
        now = time.time()
        candidate_id = uuid.uuid4().hex
        key = _content_key(draft.content)
        if not key:
            raise ValueError("候选内容归一化后为空")
        try:
            async with self.db.transaction():
                await self.db.execute(
                    "INSERT INTO reading_candidates"
                    "(id, content, content_key, boundary, counterexample, support_works,"
                    " support_viewpoints, status, revision, retired_reason, created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        candidate_id,
                        draft.content,
                        key,
                        draft.boundary,
                        draft.counterexample,
                        _dumps_list(draft.support_works),
                        _dumps_list(draft.support_viewpoints),
                        _STATUS_CANDIDATE.value,
                        1,
                        "",
                        now,
                        now,
                    ),
                )
                await self._append_event(candidate_id, "created", "")
        except aiosqlite.IntegrityError as exc:
            raise CandidateDuplicateError(key) from exc
        candidate = await self.get_candidate(candidate_id)
        if candidate is None:  # 已提交却读不到：库异常，不能当成"不存在"
            raise RuntimeError("候选写入后读回失败")
        return candidate

    async def add_observing_candidate(
        self,
        draft: CandidateDraft,
        *,
        review: ReviewDraft,
        reason: str = "结构门禁通过",
    ) -> PersonaCandidate:
        """门禁通过后的单事务落库：评审记录 → candidate → created 事件 → observing 事件。

        五个写入共用**同一个**事务：``add_candidate`` 与 ``transition`` 内部也各开
        ``db.transaction()``，但 ``DB.transaction`` 在已有事务时直接复用（不 BEGIN/COMMIT），
        所以它们不会中途提交，回滚责任归本方法所处的那个最外层事务。任一写入或最终提交
        失败，候选行、评审记录连同 created/observing 两个事件一起回滚——库里既不会留下
        「建好了却没进 observing」的搁置候选，也不会出现「有候选没有评审」或「有评审判定
        通过却没有候选」的半条记录。重复内容抛 ``CandidateDuplicateError``，同样零写入。

        ``review`` 是这一轮的模型意见（allow/review，含执行失败类别）：模型意见与人工生命
        周期是两条轴，写进独立的 ``reading_reviews`` 表，不塞进候选列，也不改写候选状态。
        事务体只有写库（无模型/网络调用）；状态白名单与 revision 乐观并发规则仍由
        ``transition`` 判定，本方法不绕过。
        """
        async with self.db.transaction():
            candidate = await self.add_candidate(draft)
            await self.add_review(
                candidate_id=candidate.id, content=draft.content, review=review
            )
            return await self.transition(
                candidate.id,
                to_status=_STATUS_OBSERVING,
                expected_revision=candidate.revision,
                reason=reason,
            )

    async def get_candidate(self, candidate_id: str) -> PersonaCandidate | None:
        row = await self.db.query_one(
            "SELECT * FROM reading_candidates WHERE id=?", (candidate_id,)
        )
        return _candidate_from_row(row) if row else None

    async def list_candidates_page(
        self,
        *,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = PAGE_DEFAULT,
    ) -> tuple[list[PersonaCandidate], str | None]:
        """按创建时间倒序的 keyset 分页（管理端）。

        排序键是不可变的 `(created_at, id)`：状态迁移只改 `updated_at`/`revision`，
        所以翻页中途采纳/拒绝一条，后面的行既不会重复也不会遗漏（按 `updated_at`
        排序则会让刚改过的行跳到最前，被翻过的位置再出现一次）。
        游标只含 `(created_at, id)`，与 `status` 正交：翻页中途换 `status` 仍合法，
        结果只收窄。多取一行判断续页，多出的那行不返回；末页/空库游标为 `None`。
        `limit` 夹紧到 `[1, MAX_PAGE_ITEMS]`，超上限截断不报错。非法游标抛
        `InvalidCursorError`（接口层转 400）。只读：不改 `revision`、不追加事件。
        """
        try:
            size = int(limit)
        except (TypeError, ValueError):
            size = PAGE_DEFAULT
        size = min(max(size, 1), MAX_PAGE_ITEMS)
        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("status = ?")
            params.append(status)
        if cursor:
            created_at, candidate_id = _decode_keyset_cursor(cursor)
            where.append("(created_at < ? OR (created_at = ? AND id < ?))")
            params.extend([created_at, created_at, candidate_id])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = await self.db.query(
            f"SELECT * FROM reading_candidates{clause}"
            " ORDER BY created_at DESC, id DESC LIMIT ?",
            (*params, size + 1),
        )
        page = rows[:size]
        next_cursor = (
            _encode_keyset_cursor(page[-1]["created_at"], page[-1]["id"])
            if len(rows) > size and page
            else None
        )
        return [_candidate_from_row(row) for row in page], next_cursor

    async def transition(
        self,
        candidate_id: str,
        *,
        to_status: CandidateStatus,
        expected_revision: int,
        reason: str = "",
    ) -> PersonaCandidate:
        """按合法路径迁移候选状态；revision 不符或路径非法时记事件并抛错。"""
        to_status = CandidateStatus(to_status)
        row = await self.db.query_one(
            "SELECT * FROM reading_candidates WHERE id=?", (candidate_id,)
        )
        if row is None:
            await self._append_event(candidate_id, "missing", "候选不存在")
            raise CandidateNotFound(candidate_id)
        actual_revision = int(row["revision"])
        if actual_revision != int(expected_revision):
            await self._append_event(
                candidate_id,
                "conflict",
                f"revision 期望 {expected_revision}，实际 {actual_revision}",
            )
            raise CandidateRevisionConflict(candidate_id, expected_revision, actual_revision)
        current = CandidateStatus(row["status"])
        if to_status not in _ALLOWED_TRANSITIONS[current]:
            await self._append_event(
                candidate_id,
                "illegal",
                f"{row['status']} → {to_status.value}",
            )
            raise CandidateTransitionError(candidate_id, current, to_status)

        now = time.time()
        detail = (reason or "").strip()
        raced_revision: int | None = None
        updated = False
        async with self.db.transaction():
            if to_status is _STATUS_RETIRED:
                affected = await self.db.execute_mod(
                    "UPDATE reading_candidates SET status=?, retired_reason=?,"
                    " revision = revision + 1, updated_at = ?"
                    " WHERE id=? AND revision=?",
                    (to_status.value, detail, now, candidate_id, actual_revision),
                )
            elif to_status is _STATUS_REJECTED:
                # 拒绝理由与撤回理由分开落列：面板与导出都靠列取值，不能只留在事件表
                affected = await self.db.execute_mod(
                    "UPDATE reading_candidates SET status=?, rejected_reason=?,"
                    " revision = revision + 1, updated_at = ?"
                    " WHERE id=? AND revision=?",
                    (to_status.value, detail, now, candidate_id, actual_revision),
                )
            else:
                affected = await self.db.execute_mod(
                    "UPDATE reading_candidates SET status=?,"
                    " revision = revision + 1, updated_at = ?"
                    " WHERE id=? AND revision=?",
                    (to_status.value, now, candidate_id, actual_revision),
                )
            if affected == 1:
                await self._append_event(candidate_id, to_status.value, detail)
                updated = True
            else:
                current_row = await self.db.query_one(
                    "SELECT revision FROM reading_candidates WHERE id=?", (candidate_id,)
                )
                raced_revision = int(current_row["revision"]) if current_row else None
        if not updated:
            # 并发落败：条件更新未生效，事务已正常退出（没有要提交的写入），
            # 事件必须在事务外写，否则随异常回滚，落败方就查不到任何 conflict 行。
            await self.add_event(
                kind="conflict",
                detail=f"并发落败：期望 revision {actual_revision}，实际 {raced_revision}",
                candidate_id=candidate_id,
            )
            raise CandidateRevisionConflict(candidate_id, actual_revision, raced_revision)
        candidate = await self.get_candidate(candidate_id)
        if candidate is None:
            raise RuntimeError("候选写入后读回失败")
        return candidate

    async def adopted_for_prompt(self, limit: int) -> list[PersonaCandidate]:
        """注入 prompt 的已采纳倾向：按最近更新取，限额只影响选取不影响状态。"""
        rows = await self.db.query(
            "SELECT * FROM reading_candidates WHERE status=?"
            " ORDER BY updated_at DESC, id DESC LIMIT ?",
            (_STATUS_ADOPTED.value, max(1, int(limit))),
        )
        return [_candidate_from_row(row) for row in rows]

    # ---------------------------------------------------------------- 评审记录
    async def add_review(
        self, *, candidate_id: str | None, content: str, review: ReviewDraft
    ) -> CandidateReview:
        """写一条评审记录（单条 INSERT）：模型意见、理由、执行失败类别与当时的倾向摘要。

        单独写得通（无外层事务时自动提交），但产品路径总是把它包在
        ``add_observing_candidate`` / ``add_rejected_review`` 的事务里，保证「评审记录」与
        「候选/拒绝事件」要么都在、要么都不在。``candidate_id`` 为 ``None`` 表示语义拒绝
        没有建立候选，不伪造候选号。
        """
        review_id = uuid.uuid4().hex
        now = time.time()
        scoped = candidate_id or None
        await self.db.execute(
            "INSERT INTO reading_reviews"
            "(id, candidate_id, verdict, reason, failure_kind, content, created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (
                review_id,
                scoped,
                review.verdict.value,
                review.reason,
                review.failure_kind,
                content or "",
                now,
            ),
        )
        return CandidateReview(
            id=review_id,
            candidate_id=scoped,
            verdict=review.verdict,
            reason=review.reason,
            failure_kind=review.failure_kind,
            content=content or "",
            created_at=now,
        )

    async def add_rejected_review(self, *, content: str, review: ReviewDraft) -> CandidateReview:
        """语义拒绝：不建立候选，评审记录与 ``gate_rejected`` 事件同一个事务。

        拒绝记录没有 ``candidate_id``（拒绝项没有可选可采纳的对象），但保留当时的倾向
        内容与理由，面板只能只读查看。事件仍在同一个事务里写入：任一写入失败，
        记录与事件一起回滚，不会出现「事件说拒绝、记录却查不到」。
        """
        if review.verdict is not ReviewVerdict.REJECT:
            raise ValueError("拒绝记录只接受 reject 结论")
        detail = f"语义评审拒绝：{review.reason}"[:200]
        async with self.db.transaction():
            record = await self.add_review(candidate_id=None, content=content, review=review)
            await self.add_event(kind="gate_rejected", detail=detail)
            return record

    async def reviews_for_candidates(
        self, candidate_ids: Sequence[str]
    ) -> dict[str, CandidateReview]:
        """批量读候选的评审记录：一次查询，不做逐候选 N+1。

        返回 ``候选 id → 评审``；没有记录的候选不出现在结果里（调用方按缺失渲染
        ``null``，历史候选就是「未记录」，不补造结论）。
        """
        wanted = [candidate_id for candidate_id in dict.fromkeys(candidate_ids) if candidate_id]
        if not wanted:
            return {}
        rows = await self.db.query(
            "SELECT * FROM reading_reviews"
            f" WHERE candidate_id IN ({','.join('?' * len(wanted))})",
            tuple(wanted),
        )
        return {row["candidate_id"]: _review_from_row(row) for row in rows}

    async def reviews_page(
        self,
        *,
        verdict: str | None = None,
        cursor: str | None = None,
        limit: int = PAGE_DEFAULT,
    ) -> tuple[list[CandidateReview], str | None]:
        """评审记录分页（管理端只读）：按 ``(created_at, id)`` 倒序的 keyset 分页。

        与候选分页同一套游标规则：不可变排序键、``limit`` 夹紧到 ``[1, MAX_PAGE_ITEMS]``、
        多取一行判断续页、非法游标抛 ``InvalidCursorError``（接口层转 400）。
        ``verdict`` 与游标正交；语义拒绝（``candidate_id`` 为 NULL）照常出现在结果里。
        """
        try:
            size = int(limit)
        except (TypeError, ValueError):
            size = PAGE_DEFAULT
        size = min(max(size, 1), MAX_PAGE_ITEMS)
        where: list[str] = []
        params: list[Any] = []
        if verdict:
            where.append("verdict = ?")
            params.append(verdict)
        if cursor:
            created_at, review_id = _decode_keyset_cursor(cursor)
            where.append("(created_at < ? OR (created_at = ? AND id < ?))")
            params.extend([created_at, created_at, review_id])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = await self.db.query(
            f"SELECT * FROM reading_reviews{clause}"
            " ORDER BY created_at DESC, id DESC LIMIT ?",
            (*params, size + 1),
        )
        page = rows[:size]
        next_cursor = (
            _encode_keyset_cursor(page[-1]["created_at"], page[-1]["id"])
            if len(rows) > size and page
            else None
        )
        return [_review_from_row(row) for row in page], next_cursor

    # ---------------------------------------------------------------- 事件
    async def events(
        self, *, candidate_id: str = "", work_id: str = "", limit: int = 50
    ) -> list[dict]:
        """最近 limit 条事件，按发生顺序（旧→新）返回。"""
        clauses: list[str] = []
        params: list[Any] = []
        if candidate_id:
            clauses.append("candidate_id=?")
            params.append(candidate_id)
        if work_id:
            clauses.append("work_id=?")
            params.append(work_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self.db.query(
            f"SELECT * FROM reading_events{where} ORDER BY id DESC LIMIT ?",
            (*params, max(1, int(limit))),
        )
        rows.reverse()
        return rows

    # ---------------------------------------------------------------- 单书材料
    async def work_material(self, work_id: str, *, claim_limit: int = 10) -> dict:
        """取一部书可供提问的材料：等距抽取的干净观点 + 前几张张力卡。"""
        try:
            claims = await self.db.query(
                "SELECT id, claim FROM reading_viewpoints"
                " WHERE work_id = ? AND id NOT IN (SELECT viewpoint_id FROM reading_paratext)"
                " ORDER BY id",
                (work_id,),
            )
        except Exception:
            claims = await self.db.query(
                "SELECT id, claim FROM reading_viewpoints WHERE work_id = ? ORDER BY id",
                (work_id,),
            )
        if claim_limit > 0 and len(claims) > claim_limit:
            step = (len(claims) - 1) / (claim_limit - 1) if claim_limit > 1 else 0
            claims = [claims[round(index * step)] for index in range(claim_limit)]
        tensions = await self.db.query(
            "SELECT id, viewpoint_a, viewpoint_b, nature, handling FROM reading_tensions"
            " WHERE work_id = ? ORDER BY id LIMIT 3",
            (work_id,),
        )
        return {"claims": claims, "tensions": tensions}

    # ---------------------------------------------------------------- 自我总结
    async def add_self_summary(
        self, *, content: str, source_ids: list[str], model: str
    ) -> dict:
        now = time.time()
        summary_id = uuid.uuid4().hex
        await self.db.execute(
            "INSERT INTO reading_self_summaries(id, content, source_count, source_ids,"
            " model, status, revision, created_at, updated_at)"
            " VALUES(?,?,?,?,?,'pending',1,?,?)",
            (summary_id, content.strip(), len(source_ids),
             json.dumps(source_ids, ensure_ascii=False), model, now, now),
        )
        row = await self.get_self_summary(summary_id)
        assert row is not None
        return row

    async def get_self_summary(self, summary_id: str) -> dict | None:
        return await self.db.query_one(
            "SELECT * FROM reading_self_summaries WHERE id = ?", (summary_id,)
        )

    async def list_self_summaries(self, *, limit: int = 20) -> list[dict]:
        capped = max(1, min(int(limit), MAX_PAGE_ITEMS))
        return await self.db.query(
            "SELECT * FROM reading_self_summaries ORDER BY created_at DESC, id DESC LIMIT ?",
            (capped,),
        )

    async def latest_approved_summary(self) -> dict | None:
        """最近一条已确认的自我总结；没有则 None（注入段据此整段省略）。"""
        return await self.db.query_one(
            "SELECT * FROM reading_self_summaries WHERE status = 'approved'"
            " ORDER BY created_at DESC, id DESC LIMIT 1"
        )

    async def decide_self_summary(
        self, summary_id: str, *, status: str, note: str, expected_revision: int
    ) -> dict:
        now = time.time()
        changed = await self.db.execute_mod(
            "UPDATE reading_self_summaries SET status = ?, note = ?,"
            " revision = revision + 1, updated_at = ? WHERE id = ? AND revision = ?",
            (status, note, now, summary_id, int(expected_revision)),
        )
        if changed == 0:
            raise ReflectionConflict(f"总结已变更（期望 revision {expected_revision}）")
        row = await self.get_self_summary(summary_id)
        assert row is not None
        return row

    # ---------------------------------------------------------------- 心的回应
    async def create_reflection(self, *, topic: str, question: str, context: str) -> dict:
        """登记一个开放问题：材料、提问与上下文快照一起存，等待心回应。"""
        now = time.time()
        reflection_id = uuid.uuid4().hex
        await self.db.execute(
            "INSERT INTO reading_reflections(id, topic, question, context, status, revision,"
            " created_at, updated_at) VALUES(?,?,?,?,'open',1,?,?)",
            (reflection_id, topic.strip(), question.strip(), context.strip(), now, now),
        )
        row = await self.get_reflection(reflection_id)
        assert row is not None
        return row

    async def get_reflection(self, reflection_id: str) -> dict | None:
        return await self.db.query_one(
            "SELECT * FROM reading_reflections WHERE id = ?", (reflection_id,)
        )

    async def find_reflection_by_question(self, question: str) -> dict | None:
        """全表精确查重，不受分页 MAX_PAGE_ITEMS=100 截断限制。"""
        return await self.db.query_one(
            "SELECT * FROM reading_reflections WHERE question = ? ORDER BY created_at DESC, id DESC LIMIT 1",
            (question,),
        )

    async def list_reflections(
        self, *, limit: int = 50, status: str = "", offset: int = 0, decision: str = ""
    ) -> list[dict]:
        capped = max(1, min(int(limit), MAX_PAGE_ITEMS))
        skip = max(0, int(offset))
        clauses: list[str] = []
        args: list[object] = []
        if status:
            clauses.append("status = ?")
            args.append(status)
        if decision == "none":
            clauses.append("(decision IS NULL OR decision = '')")
        elif decision:
            clauses.append("decision = ?")
            args.append(decision)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = await self.db.query(
            "SELECT * FROM reading_reflections" + where
            + " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (*args, capped, skip),
        )
        return rows

    async def save_reflection_answer(
        self, reflection_id: str, *, answer: str, answer_kind: str, model: str, error: str = ""
    ) -> dict:
        """写入心的回应；失败也要落库，不能留一个「看起来没问过」的空记录。"""
        now = time.time()
        status = "failed" if error else "answered"
        await self.db.execute_mod(
            "UPDATE reading_reflections SET answer = ?, answer_kind = ?, model = ?,"
            " status = ?, error = ?, decision = '', decision_reason = '',"
            " revision = revision + 1, updated_at = ? WHERE id = ?",
            (answer, answer_kind, model, status, error[:400], now, reflection_id),
        )
        row = await self.get_reflection(reflection_id)
        assert row is not None
        return row

    async def decide_reflection(
        self, reflection_id: str, *, decision: str, reason: str, expected_revision: int
    ) -> dict:
        """人工决定（采纳/搁置/不采纳）。旧 revision 一律冲突，不静默覆盖。"""
        now = time.time()
        changed = await self.db.execute_mod(
            "UPDATE reading_reflections SET decision = ?, decision_reason = ?,"
            " status = 'decided', revision = revision + 1, updated_at = ?"
            " WHERE id = ? AND revision = ?",
            (decision, reason, now, reflection_id, int(expected_revision)),
        )
        if changed == 0:
            raise ReflectionConflict(f"回应已变更（期望 revision {expected_revision}）")
        row = await self.get_reflection(reflection_id)
        assert row is not None
        return row

    async def archive_and_reset_reflection(
        self, reflection_id: str, *, reason: str, expected_revision: int
    ) -> dict:
        """重答前：把当前回答与决定存进归档表，再把这条回应清回待答。

        两步在同一事务里：归档失败就不清空，避免旧原话丢失。
        """
        row = await self.get_reflection(reflection_id)
        if row is None:
            raise KeyError(reflection_id)
        if int(row["revision"]) != int(expected_revision):
            raise ReflectionConflict(f"回应已变更（期望 revision {expected_revision}）")
        now = time.time()
        async with self.db.transaction():
            if (row["answer"] or "").strip():
                await self.db.execute(
                    "INSERT INTO reading_reflection_archive(id, reflection_id, answer, answer_kind,"
                    " model, decision, decision_reason, reason, answered_at, archived_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, reflection_id, row["answer"], row["answer_kind"] or "",
                     row["model"] or "", row["decision"] or "", row["decision_reason"] or "",
                     reason, row["updated_at"], now),
                )
            changed = await self.db.execute_mod(
                "UPDATE reading_reflections SET answer = '', answer_kind = '', error = '',"
                " decision = '', decision_reason = '', status = 'open', revision = revision + 1,"
                " updated_at = ? WHERE id = ? AND revision = ?",
                (now, reflection_id, int(expected_revision)),
            )
            if changed == 0:
                raise ReflectionConflict(f"回应已变更（期望 revision {expected_revision}）")
        fresh = await self.get_reflection(reflection_id)
        assert fresh is not None
        return fresh

    async def reflection_archive(self, reflection_id: str) -> list[dict]:
        return await self.db.query(
            "SELECT * FROM reading_reflection_archive WHERE reflection_id = ?"
            " ORDER BY archived_at, id",
            (reflection_id,),
        )

    async def adopted_reflections_fingerprint(self) -> tuple[int, float]:
        row = await self.db.query_one(
            "SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), 0.0) AS latest"
            " FROM reading_reflections WHERE decision = 'adopt' AND answer != ''"
        )
        if not row:
            return 0, 0.0
        return int(row["cnt"] or 0), float(row["latest"] or 0.0)

    async def adopted_reflections_for_recall(self) -> list[dict]:
        """读取全部已采纳且非空的阅读回应，供按话题按需召回缓存使用。"""
        return await self.db.query(
            "SELECT id, topic, question, answer, updated_at FROM reading_reflections"
            " WHERE decision = 'adopt' AND answer != ''"
            " ORDER BY updated_at DESC, id DESC"
        )

    async def freshest_reflection(self, *, max_age_hours: int = 72) -> dict | None:
        """读取最近 max_age_hours 小时内最新一条非空阅读回应，供自然聊起。
        开启自动审核时仅允许已采纳（decision='adopt'）记录进入对话上下文，防止未审或存疑内容提前泄漏。
        """
        from botheart import config as _cfg

        cutoff = time.time() - max(1, int(max_age_hours)) * 3600
        if getattr(_cfg.settings, "reading_auto_review_enabled", False):
            where = "decision = 'adopt' AND answer != '' AND updated_at >= ?"
        else:
            where = "(status = 'answered' OR decision = 'adopt') AND decision NOT IN ('reject', 'defer') AND answer != '' AND updated_at >= ?"
        return await self.db.query_one(
            "SELECT id, topic, question, answer, status, decision, updated_at FROM reading_reflections"
            f" WHERE {where}"
            " ORDER BY updated_at DESC, id DESC LIMIT 1",
            (cutoff,),
        )

    async def prune_failed_events(self, *, keep_failed: int = 500) -> int:
        """清理历史离线抽取失败事件噪音，保留全部自主阅读/采纳/审阅事件。"""
        keep = max(50, int(keep_failed))
        return await self.db.execute_mod(
            "DELETE FROM reading_events WHERE kind = 'failed'"
            " AND id NOT IN (SELECT id FROM reading_events WHERE kind = 'failed' ORDER BY id DESC LIMIT ?)",
            (keep,),
        )

    async def archive_stale_observing_candidates(
        self, *, older_than_days: int = 30, reason: str = "旧候选池长期积压，已收敛归档至阅读回应主线"
    ) -> int:
        """把长期积压的 observing 旧候选安全归档为 rejected，不触碰已采纳条目。"""
        cutoff = time.time() - max(1, int(older_than_days)) * 86400
        rows = await self.db.query(
            "SELECT id, revision FROM reading_candidates WHERE status = 'observing' AND updated_at < ?",
            (cutoff,),
        )
        archived = 0
        for row in rows:
            try:
                await self.transition(
                    row["id"],
                    to_status=CandidateStatus.REJECTED,
                    expected_revision=int(row["revision"]),
                    reason=reason,
                )
                archived += 1
            except (CandidateNotFound, CandidateRevisionConflict, CandidateTransitionError):
                continue
        return archived

    async def add_event(
        self, *, kind: str, detail: str = "", candidate_id: str = "", work_id: str = ""
    ) -> None:
        """写一条阅读事件；事件的挂载点按「事件属于谁」决定，互不替代。

        - 候选事件带 ``candidate_id``：created / observing / adopted / rejected /
          retired / conflict / illegal / missing。
        - 入库事件带 ``work_id``：``failed``（某一段抽取或写入失败）与 ``truncated``
          （单段观点超限被丢弃）确实只属于那一部作品。
        - 提案/选书层事件（``gate_rejected`` / ``propose_failed`` / ``plan_failed``）
          **不带** ``work_id``：一次提案可以横跨多部作品，硬挂到其中一部就是伪造归属，
          这类行只能从全局事件流 ``GET /api/reading/events`` 读到，不在作品详情里。
        """
        await self.db.execute(
            "INSERT INTO reading_events(candidate_id, work_id, kind, detail, created_at)"
            " VALUES(?,?,?,?,?)",
            (candidate_id or "", work_id or "", kind, detail or "", time.time()),
        )

    async def _append_event(self, candidate_id: str, kind: str, detail: str) -> None:
        """候选事件的内部便捷写法：转调 add_event。"""
        await self.add_event(kind=kind, detail=detail, candidate_id=candidate_id)


def _work_from_row(row: dict[str, Any]) -> dict:
    """作品行转为普通 dict；tags 存 JSON 文本，读出为 list[str]。"""
    work = dict(row)
    work["tags"] = _loads_list(work.get("tags"))
    return work
