"""阅读观点/张力的重复合并（consolidate）：按严格身份键删除重复行并修复候选引用。

语义边界（刻意做得很窄，任何「看起来像同一句」的判断都不在这里做）：

- 观点重复 = ``work_id + 归一化 claim + 归一化 context`` 完全相同；
  张力重复 = ``work_id + 归一化 viewpoint_a + viewpoint_b + nature + handling`` 完全相同。
  归一化只做两件事：压缩内部空白、剥离**尾部**省略号（``……`` / ``...``）。
  不改大小写、不做全半角/标点转换、不做语义或向量相似度判断——近似合并是另一件事，
  必须由显式规则或人工确认，不能用「模型觉得像」代替判重。
- 组内保留 ``created_at`` 最早的一条；时间戳相同则保留 id 最小的一条，其余删除。
  （扫描顺序即 ``created_at ASC, id ASC``；``created_at`` 为 NULL 按 SQLite 语义排最前。）
- 同一事务内把 ``reading_candidates.support_viewpoints`` 中指向被删观点的 id 换成存活
  id，并去重保序；只改这一列，不动 ``status`` / ``revision`` / ``updated_at``、
  不动理由列、不写 ``reading_events``、不删候选。
- ``dry_run`` 只读：不写库，返回完整报告（分组、保留/删除 id、重指向候选、证据警告）。
  连「写」的接口都不给只读连接（见 ``ReadOnlyDatabase``），因此 dry-run 不写库是结构性
  保证，不是调用纪律。
- 第二次 apply 必须是空操作：第一次合并后不再有重复组，候选引用也不再命中被删 id，
  重复执行不会二次改动，运维可以放心重跑。

不做的事：跨作品合并、语义/向量近似合并、候选自身的去重（``content_key`` 已由
``ReadingStore.add_candidate`` 的唯一约束管）、张力对观点 id 的重指向（张力存的是文字
描述而非观点 id）、以及任何人格文件读写。
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol, cast

import aiosqlite

from botheart.core.db import DB

_WHITESPACE = re.compile(r"\s+")
# 尾部省略号：一个或多个 "…"，或两个以上连续的 "."（"..." 属省略号，单个 "." 是句读）
_TRAILING_ELLIPSIS = re.compile(r"(?:…+|\.{2,})+$")

_KIND_VIEWPOINT = "viewpoint"
_KIND_TENSION = "tension"

# 一条 DELETE 的 id 个数上限：SQLite 的变量上限随版本变化，取一个保守值分批。
_DELETE_CHUNK = 500

# 候选证据警告的原因码（稳定字符串，便于脚本/面板按码统计，不解析中文）。
EVIDENCE_UNREADABLE = "support_viewpoints_unreadable"
EVIDENCE_EMPTY = "no_support_viewpoints"
EVIDENCE_MISSING = "all_support_viewpoints_missing"


class QueryableDB(Protocol):
    """``scan`` 需要的最小接口：只有查询，没有写。

    只读适配器与 ``DB`` 都满足它，因此「读路径」在类型上就拿不到写方法。
    """

    async def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]: ...


class ReadOnlyDatabase:
    """以 ``file:...?mode=ro`` 打开的只读数据库适配（dry-run 专用）。

    只暴露 ``query``：没有 ``execute`` / ``execute_mod`` / ``transaction``，
    所以拿它去 apply 会在 ``_require_writable`` 处直接抛 ``TypeError``，
    不会出现「以为在 dry-run，其实写了一半」。
    """

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    @classmethod
    async def open(cls, path: str | Path) -> "ReadOnlyDatabase":
        uri = f"file:{Path(path).resolve().as_posix()}?mode=ro"
        conn = await aiosqlite.connect(uri, uri=True)
        conn.row_factory = aiosqlite.Row
        return cls(conn)

    async def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        cur = await self._conn.execute(sql, params)
        rows = await cur.fetchall()
        return [dict(row) for row in rows]

    async def close(self) -> None:
        await self._conn.close()


def normalize_identity(text: str | None) -> str:
    """身份归一化：压缩空白 + 剥离尾部省略号；其余一律原样保留。

    只吸收排版噪声，不改变可区分性：大小写、句中标点、全半角差异都会留在键里，
    因此「看起来差不多」的两行不会被当成重复行删掉。
    """
    squeezed = _WHITESPACE.sub(" ", (text or "").strip())
    while True:
        match = _TRAILING_ELLIPSIS.search(squeezed)
        if match is None:
            return squeezed
        # 去掉尾部省略号后，原本夹在中间的空格变成尾部空格：一并收回，
        # 否则 "同一句 …" 与 "同一句" 会得到不同的键。
        squeezed = squeezed[: match.start()].rstrip()


def _viewpoint_identity(row: dict[str, Any]) -> tuple[str, ...]:
    return (
        str(row["work_id"]),
        normalize_identity(row["claim"]),
        normalize_identity(row["context"]),
    )


def _tension_identity(row: dict[str, Any]) -> tuple[str, ...]:
    return (
        str(row["work_id"]),
        normalize_identity(row["viewpoint_a"]),
        normalize_identity(row["viewpoint_b"]),
        normalize_identity(row["nature"]),
        normalize_identity(row["handling"]),
    )


@dataclass(frozen=True)
class ConsolidationGroup:
    """一组归一化后完全相同的行：留一条，删其余。"""

    kind: str
    identity: tuple[str, ...]
    kept_id: str
    deleted_ids: tuple[str, ...]


@dataclass(frozen=True)
class Repoint:
    """一条候选的 ``support_viewpoints`` 改写计划（只换 id，不改别的列）。"""

    candidate_id: str
    before: tuple[str, ...]
    after: tuple[str, ...]
    replaced: tuple[tuple[str, str], ...]
    # 扫描时读到的原始文本：apply 用它做条件更新，期间被改动就整笔回滚（不覆盖别人的写）
    raw_before: str = field(default="", repr=False)


@dataclass(frozen=True)
class EvidenceWarning:
    """候选证据不足警告：只报告，不删候选、不改候选内容。"""

    candidate_id: str
    reason: str
    missing_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConsolidationReport:
    """一次扫描（或一次 apply）的完整结果。"""

    dry_run: bool
    scanned_viewpoints: int
    scanned_tensions: int
    scanned_candidates: int
    viewpoint_groups: tuple[ConsolidationGroup, ...]
    tension_groups: tuple[ConsolidationGroup, ...]
    repoints: tuple[Repoint, ...]
    warnings: tuple[EvidenceWarning, ...]

    @property
    def deleted_viewpoint_ids(self) -> tuple[str, ...]:
        return tuple(i for g in self.viewpoint_groups for i in g.deleted_ids)

    @property
    def deleted_tension_ids(self) -> tuple[str, ...]:
        return tuple(i for g in self.tension_groups for i in g.deleted_ids)

    @property
    def repointed_candidate_count(self) -> int:
        return len(self.repoints)

    @property
    def is_noop(self) -> bool:
        """没有任何删除、也没有任何候选改写：apply 时连事务都不开。"""
        return not (self.deleted_viewpoint_ids or self.deleted_tension_ids or self.repoints)

    @property
    def mode_label(self) -> str:
        return "dry-run（不写库）" if self.dry_run else "apply（已写库）"

    def describe(self) -> list[str]:
        """给 CLI 打印的中文摘要（只计数与 id，不打印正文）。"""
        lines = [
            f"模式：{self.mode_label}",
            "扫描：观点 {v} 条、张力 {t} 条、候选 {c} 条".format(
                v=self.scanned_viewpoints,
                t=self.scanned_tensions,
                c=self.scanned_candidates,
            ),
        ]
        if self.is_noop:
            lines.append("空操作：没有可合并的重复行，也没有需要改写的候选（库内容未变）")
        else:
            verb = "将删除" if self.dry_run else "已删除"
            if self.deleted_viewpoint_ids:
                lines.append(f"{verb}观点 {len(self.deleted_viewpoint_ids)} 条")
            if self.deleted_tension_ids:
                lines.append(f"{verb}张力 {len(self.deleted_tension_ids)} 条")
            if self.repoints:
                lines.append(f"{'将' if self.dry_run else '已'}重指向候选 {len(self.repoints)} 条")
        if self.warnings:
            lines.append(f"候选证据警告 {len(self.warnings)} 条（只警告，不删候选）")
        for group in self.viewpoint_groups + self.tension_groups:
            lines.append(
                f"  {group.kind}: {' / '.join(group.identity)}"
                f" → 保留 {group.kept_id}，删除 {'、'.join(group.deleted_ids)}"
            )
        for repoint in self.repoints:
            lines.append(
                f"  候选 {repoint.candidate_id}:"
                f" {'、'.join(repoint.before)} → {'、'.join(repoint.after)}"
            )
        for warning in self.warnings:
            missing = f"（缺失：{'、'.join(warning.missing_ids)}）" if warning.missing_ids else ""
            lines.append(f"  警告 {warning.candidate_id}: {warning.reason}{missing}")
        return lines

    def render_markdown(self) -> str:
        """运行报告（Markdown）：列出分组、保留/删除 id、候选重指向与证据警告。"""
        lines = [
            "# 阅读观点/张力合并报告",
            "",
            f"- 模式：{self.mode_label}",
            "- 扫描：观点 {v} 条、张力 {t} 条、候选 {c} 条".format(
                v=self.scanned_viewpoints,
                t=self.scanned_tensions,
                c=self.scanned_candidates,
            ),
            f"- 删除观点：{len(self.deleted_viewpoint_ids)} 条",
            f"- 删除张力：{len(self.deleted_tension_ids)} 条",
            f"- 重指向候选：{len(self.repoints)} 条",
            f"- 候选证据警告：{len(self.warnings)} 条（只警告，不删候选）",
            f"- 结论：{'空操作（无重复行，无候选改写）' if self.is_noop else '有变更'}",
            "",
            "## 观点（reading_viewpoints）",
            "",
        ]
        if self.viewpoint_groups:
            lines += ["| 保留 id | 删除 id | 身份键（work_id / claim / context） |", "| --- | --- | --- |"]
            for group in self.viewpoint_groups:
                lines.append(
                    f"| `{_cell(group.kept_id)}` | {'、'.join(f'`{i}`' for i in group.deleted_ids)}"
                    f" | {_cell(' / '.join(group.identity))} |"
                )
        else:
            lines.append("（无）")

        lines += ["", "## 张力（reading_tensions）", ""]
        if self.tension_groups:
            lines += [
                "| 保留 id | 删除 id | 身份键（work_id / a / b / nature / handling） |",
                "| --- | --- | --- |",
            ]
            for group in self.tension_groups:
                lines.append(
                    f"| `{_cell(group.kept_id)}` | {'、'.join(f'`{i}`' for i in group.deleted_ids)}"
                    f" | {_cell(' / '.join(group.identity))} |"
                )
        else:
            lines.append("（无）")

        lines += ["", "## 候选重指向（reading_candidates.support_viewpoints）", ""]
        if self.repoints:
            lines += ["| 候选 id | 改写前 | 改写后 | 替换 |", "| --- | --- | --- | --- |"]
            for repoint in self.repoints:
                replaced = "、".join(f"{old}→{new}" for old, new in repoint.replaced) or "（仅去重）"
                lines.append(
                    f"| `{_cell(repoint.candidate_id)}` | {'、'.join(repoint.before)}"
                    f" | {'、'.join(repoint.after)} | {_cell(replaced)} |"
                )
        else:
            lines.append("（无）")

        lines += ["", "## 候选证据警告", ""]
        if self.warnings:
            lines += ["| 候选 id | 原因码 | 缺失 id |", "| --- | --- | --- |"]
            for warning in self.warnings:
                missing = "、".join(warning.missing_ids) or "（无）"
                lines.append(
                    f"| `{_cell(warning.candidate_id)}` | {_cell(warning.reason)}"
                    f" | {_cell(missing)} |"
                )
        else:
            lines.append("（无）")
        lines.append("")
        return "\n".join(lines)


def _cell(text: str) -> str:
    """表格单元格转义：竖线与换行会把 Markdown 表格切坏。"""
    return str(text).replace("|", "\\|").replace("\n", " ")


def _chunks(items: tuple[str, ...], size: int = _DELETE_CHUNK) -> Iterator[tuple[str, ...]]:
    for start in range(0, len(items), size):
        yield items[start: start + size]


def _group(
    rows: list[dict[str, Any]],
    kind: str,
    identity_of: Callable[[dict[str, Any]], tuple[str, ...]],
) -> tuple[tuple[ConsolidationGroup, ...], dict[str, str]]:
    """按身份键分组；组内首行（``created_at`` 最早、其次 id 最小）存活。

    ``rows`` 必须是 ``ORDER BY created_at ASC, id ASC`` 的结果：保留规则就体现在这个
    顺序上，不在 Python 里再排序（避免与 SQLite 的 NULL/比较语义各说各话）。
    """
    buckets: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for row in rows:
        buckets.setdefault(identity_of(row), []).append(row)
    groups: list[ConsolidationGroup] = []
    mapping: dict[str, str] = {}
    for identity, members in buckets.items():
        if len(members) < 2:
            continue
        kept_id = str(members[0]["id"])
        deleted = tuple(str(member["id"]) for member in members[1:])
        groups.append(
            ConsolidationGroup(
                kind=kind, identity=identity, kept_id=kept_id, deleted_ids=deleted
            )
        )
        for viewpoint_id in deleted:
            mapping[viewpoint_id] = kept_id
    return tuple(groups), mapping


def _parse_support_viewpoints(text: str | None) -> list[str] | None:
    """解析候选的 ``support_viewpoints``：坏数据返回 ``None``（不猜、不重写）。

    与 ``ReadingStore`` 的读取口径不同：那边坏数据退化为空列表（只影响展示），
    这里若也退化，就会把「读不懂的引用」静默改写成空列表，等于抹掉证据。
    因此非 JSON / 非列表 / 含非字符串元素一律标为不可读，交由警告报告给人工。
    """
    if text is None or not str(text).strip():
        return []
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return list(value)


def _dedupe(items: Iterable[str]) -> list[str]:
    """去重保序（首次出现的位置胜出）。"""
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def _plan_candidates(
    rows: list[dict[str, Any]], mapping: dict[str, str], alive: set[str]
) -> tuple[tuple[Repoint, ...], tuple[EvidenceWarning, ...]]:
    """算出候选改写计划与证据警告；纯计算，不写库。

    改写只针对 ``support_viewpoints`` 里真的出现了被删 id 的候选：与本次合并无关的
    候选（哪怕自身列表有重复）一个字节都不动，避免「顺手修」造成不可解释的差异。
    """
    repoints: list[Repoint] = []
    warnings: list[EvidenceWarning] = []
    for row in rows:
        candidate_id = str(row["id"])
        raw = row["support_viewpoints"]
        parsed = _parse_support_viewpoints(raw)
        if parsed is None:
            warnings.append(EvidenceWarning(candidate_id, EVIDENCE_UNREADABLE))
            continue
        effective = _dedupe(mapping.get(item, item) for item in parsed)
        if not parsed:
            warnings.append(EvidenceWarning(candidate_id, EVIDENCE_EMPTY))
        else:
            missing = tuple(_dedupe(item for item in effective if item not in alive))
            if missing and len(missing) == len(effective):
                warnings.append(EvidenceWarning(candidate_id, EVIDENCE_MISSING, missing))
        if any(item in mapping for item in parsed):
            replaced: list[tuple[str, str]] = []
            for item in parsed:
                survivor = mapping.get(item)
                if survivor is not None and (item, survivor) not in replaced:
                    replaced.append((item, survivor))
            repoints.append(
                Repoint(
                    candidate_id=candidate_id,
                    before=tuple(parsed),
                    after=tuple(effective),
                    replaced=tuple(replaced),
                    raw_before="" if raw is None else str(raw),
                )
            )
    return tuple(repoints), tuple(warnings)


async def scan(db: QueryableDB) -> ConsolidationReport:
    """只读扫描：给出完整合并计划（不改库）。"""
    viewpoints = await db.query(
        "SELECT id, work_id, claim, context FROM reading_viewpoints"
        " ORDER BY created_at ASC, id ASC"
    )
    viewpoint_groups, mapping = _group(viewpoints, _KIND_VIEWPOINT, _viewpoint_identity)
    tensions = await db.query(
        "SELECT id, work_id, viewpoint_a, viewpoint_b, nature, handling FROM reading_tensions"
        " ORDER BY created_at ASC, id ASC"
    )
    tension_groups, tension_mapping = _group(tensions, _KIND_TENSION, _tension_identity)
    candidates = await db.query(
        "SELECT id, support_viewpoints FROM reading_candidates ORDER BY id ASC"
    )
    combined_mapping = {**mapping, **tension_mapping}
    alive = (
        ({str(row["id"]) for row in viewpoints} | {str(row["id"]) for row in tensions})
        - set(combined_mapping)
    )
    repoints, warnings = _plan_candidates(candidates, combined_mapping, alive)
    return ConsolidationReport(
        dry_run=True,
        scanned_viewpoints=len(viewpoints),
        scanned_tensions=len(tensions),
        scanned_candidates=len(candidates),
        viewpoint_groups=viewpoint_groups,
        tension_groups=tension_groups,
        repoints=repoints,
        warnings=warnings,
    )


def _require_writable(db: Any) -> None:
    """apply 前显式检查可写接口：只读适配器只能 dry-run，不能「假装写成功」。"""
    missing = [
        name for name in ("transaction", "execute_mod") if not callable(getattr(db, name, None))
    ]
    if missing:
        raise TypeError(
            "apply 需要可写数据库连接，当前对象缺少：" + "、".join(missing)
            + "（只读适配器只能用于 dry-run）"
        )


async def _apply(db: DB, report: ConsolidationReport) -> None:
    """在一个事务里：删重复观点 → 删重复张力 → 改写候选引用。

    删除先、改写后：候选引用的替换表在扫描时已确定，与删除顺序无关，但先删能保证
    事务内看到的存活 id 集合与报告一致。候选 UPDATE 带原始文本条件：扫描到写入之间
    若有人改了这条候选，影响行数为 0 → 抛错回滚，绝不用旧快照覆盖新内容。
    """
    async with db.transaction():
        for table, ids in (
            ("reading_viewpoints", report.deleted_viewpoint_ids),
            ("reading_tensions", report.deleted_tension_ids),
        ):
            for chunk in _chunks(ids):
                placeholders = ",".join("?" * len(chunk))
                await db.execute_mod(
                    f"DELETE FROM {table} WHERE id IN ({placeholders})", tuple(chunk)
                )
        for repoint in report.repoints:
            payload = json.dumps(list(repoint.after), ensure_ascii=False)
            changed = await db.execute_mod(
                "UPDATE reading_candidates SET support_viewpoints=?"
                " WHERE id=? AND support_viewpoints=?",
                (payload, repoint.candidate_id, repoint.raw_before),
            )
            if changed != 1:
                raise RuntimeError(
                    f"候选 {repoint.candidate_id} 的 support_viewpoints 在合并期间被改动，已回滚"
                )


async def consolidate_reading(db: QueryableDB, *, dry_run: bool = True) -> ConsolidationReport:
    """合并重复观点/张力并修复候选引用；``dry_run=True``（默认）不写库。

    返回的报告在两种模式下结构一致：dry-run 描述「将会发生什么」，apply 描述「已发生
    什么」。无重复行且无候选改写时（例如第二次执行）不执行写操作。
    非 dry-run 时把 scan 与 _apply 放进同一个 BEGIN IMMEDIATE 事务，彻底消除并发 propose() TOCTOU。
    """
    if dry_run:
        return await scan(db)
    _require_writable(db)
    writable = cast(DB, db)
    async with writable.transaction():
        report = await scan(writable)
        if report.is_noop:
            return replace(report, dry_run=False)
        await _apply(writable, report)
    return replace(report, dry_run=False)


__all__ = [
    "EVIDENCE_EMPTY",
    "EVIDENCE_MISSING",
    "EVIDENCE_UNREADABLE",
    "ConsolidationGroup",
    "ConsolidationReport",
    "EvidenceWarning",
    "ReadOnlyDatabase",
    "Repoint",
    "consolidate_reading",
    "normalize_identity",
    "scan",
]
