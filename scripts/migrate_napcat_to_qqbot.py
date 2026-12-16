#!/usr/bin/env python3
"""NapCat → QQ 官方 bot 通道数据改写工具：默认只读演练，``--apply`` 才写库。

把通道级数据从旧通道键（如 ``qq:private:<QQ号>``）改写到新通道键（如
``qqbot:private:<openid>``）。只依赖标准库，可单独拷进容器执行。

改写范围（迁移计划「现状与风险」表 + 生成去重表）：
``messages`` / ``message_trash`` / ``channels`` / ``compaction_attempt_sources`` / ``experiences`` /
``growth_items`` / ``growth_progress`` / ``growth_reflections`` / ``memories`` /
``scheduled_tasks`` / ``approvals`` / ``tasks`` 的通道键列；
``memory_generation_attempts.scope``（通道键本身，或 ``通道键:person_id``，后缀保留）；
kv 的 ``{key}``、``compacted:{key}``、``init:{key}`` 三个键。人级数据（persons / bindings /
person_profiles 及各表的 person 列）不动；只接受私聊键，群通道一律不迁移；
只按键**精确**匹配（整键相等，或整键后紧跟 ``:``），不做模糊/前缀匹配。
回收站的原文快照和永久删除标记一起迁移，保留原平台消息 ID。

``--db PATH --old K --new K``（默认，等同 ``--dry-run``）
    以 ``file:...?mode=ro`` 只读打开库，统计各表待改写行数并列出冲突。**不写任何行**。

``--db PATH --old K --new K --apply``
    在**一个事务**里完成全部改写；出现任何不可安全处理的冲突则整体回滚。

冲突策略：
- 唯一约束冲突（``growth_items``、``compaction_attempt_sources``）→ 中止；
- 目标 kv 已存在且值不同 → 中止；值相同 → 视为已迁移：记录（含旧值）并删除旧键；
- 旧通道还有消息且目标通道也已有消息 → 中止（迁移窗口要求目标通道干净，不强行合并历史）；
- 目标 ``channels`` 行已存在 → 合并：``last_active`` 取较大值、保留新行、删旧行并记录；
- ``memory_generation_attempts`` 改写后与目标行主键相同 → 删旧行并记录（不算冲突）。

不提供反向改写：回滚靠改写前的数据库备份。

输出纪律：只输出表名、键、行 id / 指纹与计数，不输出 kv 值、消息或经历内容。
``kv_duplicate`` 只记被删旧值的长度与 sha256 前 12 位（可核对、不可还原）。

退出码：0 = 完成（演练无冲突 / 改写已提交）；1 = 有冲突或执行失败（未提交任何改动）；
2 = 参数/环境错误。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# 表 → 存放通道键的列。顺序即改写顺序。``memory_generation_attempts`` 按 scope 形态匹配，
# 其余表整列相等。
CHANNEL_COLUMNS: dict[str, str] = {
    "messages": "channel_key",
    "message_trash": "channel_key",
    "channels": "key",
    "compaction_attempt_sources": "channel_key",
    "memory_generation_attempts": "scope",
    "experiences": "channel_key",
    "growth_items": "channel_key",
    "growth_progress": "channel_key",
    "growth_reflections": "channel_key",
    "memories": "source_channel",
    "scheduled_tasks": "channel_key",
    "approvals": "channel_key",
    "tasks": "source_channel",
}
KV_PREFIXES: tuple[str, ...] = ("", "compacted:", "init:")
# ``tasks`` 由 TaskStore.init() 另行建表，不在核心 schema 里：缺表即无数据可迁，跳过并记录。
# ``message_trash`` 在旧版本中不存在。
# 其余表缺失说明目标不是完整的 BotHeart 库，直接让 SQLite 报错中止。
OPTIONAL_TABLES: frozenset[str] = frozenset({"tasks", "message_trash"})
# 改写通道键会撞上的唯一约束：表 → (约束中通道键以外的列, 用于定位行的列)。
_UNIQUE_KEYS: dict[str, tuple[tuple[str, ...], str]] = {
    "growth_items": (("person_id", "subject", "scope", "content_key"), "id"),
    "compaction_attempt_sources": (("message_id",), "message_id"),
}
_ATTEMPTS = "memory_generation_attempts"
# scope 有两种形态：通道键本身（compaction），或 ``通道键:person_id``（summary / reflection /
# growth_review）。按形态匹配、不看 kind；``{a}`` 是表别名前缀，``{k}`` 是键的参数名。
_ATTEMPT_MATCH = "({a}scope = :{k} OR substr({a}scope, 1, length(:{k}) + 1) = :{k} || ':')"
_SAMPLE_LIMIT = 20


class MigrationConflict(Exception):
    """存在不可安全处理的冲突，改写已整体回滚。``conflicts`` 与 plan 的冲突项同形。"""

    def __init__(self, conflicts: list[dict[str, Any]]) -> None:
        self.conflicts = conflicts
        summary = "; ".join(f"{c['type']}@{c['table']}:{c['key']}" for c in conflicts)
        super().__init__(f"迁移存在 {len(conflicts)} 项冲突，已中止并回滚：{summary}")


def _split_key(key: str) -> tuple[str, str, str]:
    parts = key.split(":", 2)
    if len(parts) != 3 or not all(parts):
        raise ValueError(f"通道键必须是 platform:type:id 形式：{key!r}")
    return parts[0], parts[1], parts[2]


def _validate_mapping(mapping: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    pairs = [(str(old), str(new)) for old, new in mapping]
    if not pairs:
        raise ValueError("mapping 为空：至少需要一组 旧键→新键")
    for old, new in pairs:
        if _split_key(old)[1] != "private" or _split_key(new)[1] != "private":
            raise ValueError(f"只迁移私聊通道，群通道一律不动：{old!r} → {new!r}")
    olds = [old for old, _ in pairs]
    news = [new for _, new in pairs]
    if len(set(olds)) != len(olds) or len(set(news)) != len(news) or set(olds) & set(news):
        # 多对一会把两个通道的历史并成一个；链式映射的结果取决于执行顺序
        raise ValueError("mapping 中每个键只能出现一次（不允许多对一、一对多或链式映射）")
    return pairs


def _item(kind: str, table: str, key: str, **detail: Any) -> dict[str, Any]:
    return {"type": kind, "table": table, "key": key, **detail}


def _tables(conn: sqlite3.Connection) -> tuple[list[str], list[str]]:
    """（参与改写的表, 缺失而跳过的可选表）。"""
    existing = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    missing = [t for t in CHANNEL_COLUMNS if t in OPTIONAL_TABLES and t not in existing]
    return [t for t in CHANNEL_COLUMNS if t not in missing], missing


def _count(conn: sqlite3.Connection, table: str, key: str) -> int:
    if table == _ATTEMPTS:
        where = _ATTEMPT_MATCH.format(a="", k="key")
    else:
        where = f"{CHANNEL_COLUMNS[table]} = :key"
    return int(
        conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", {"key": key}).fetchone()[0]
    )


def _unique_conflict(
    conn: sqlite3.Connection, table: str, old_key: str, new_key: str
) -> dict[str, Any] | None:
    columns, locator = _UNIQUE_KEYS[table]
    key_column = CHANNEL_COLUMNS[table]
    same = " AND ".join(f"n.{c}=o.{c}" for c in columns)
    rows = conn.execute(
        f"SELECT o.{locator}, n.{locator} FROM {table} o JOIN {table} n"
        f" ON n.{key_column}=? AND {same} WHERE o.{key_column}=? ORDER BY o.{locator}",
        (new_key, old_key),
    ).fetchall()
    if not rows:
        return None
    return _item(
        "unique_conflict",
        table,
        new_key,
        old_key=old_key,
        reason=f"目标通道已有 ({', '.join((key_column, *columns))}) 相同的行，改写会违反唯一约束",
        count=len(rows),
        sample=[{"row": r[0], "existing": r[1]} for r in rows[:_SAMPLE_LIMIT]],
    )


def _kv_moves(
    conn: sqlite3.Connection, old_key: str, new_key: str
) -> list[tuple[str, str, str, Any]]:
    """存在的旧 kv 键：(旧键, 新键, 处置, 旧值)。

    处置：move（目标空）/ duplicate（目标同值）/ conflict（目标异值）。
    """
    moves: list[tuple[str, str, str, Any]] = []
    for prefix in KV_PREFIXES:
        old_kv, new_kv = prefix + old_key, prefix + new_key
        src = conn.execute("SELECT value FROM kv WHERE key=?", (old_kv,)).fetchone()
        if src is None:
            continue
        dst = conn.execute("SELECT value FROM kv WHERE key=?", (new_kv,)).fetchone()
        state = "move" if dst is None else "duplicate" if dst[0] == src[0] else "conflict"
        moves.append((old_kv, new_kv, state, src[0]))
    return moves


def _kv_duplicate(old_kv: str, new_kv: str, old_value: Any) -> dict[str, Any]:
    # 值可能是 ``compacted:`` 的对话摘要正文：报告会落进备份目录，只留指纹不留原文
    text = "" if old_value is None else str(old_value)
    return _item(
        "kv_duplicate",
        "kv",
        new_kv,
        old_key=old_kv,
        old_value_len=len(text),
        old_value_sha256_12=hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
        action="目标 kv 已存在且值相同：视为已迁移，删除旧键",
    )


def _attempt_duplicates(
    conn: sqlite3.Connection, old_key: str, new_key: str
) -> dict[str, Any] | None:
    """改写后会与目标行主键 (kind, scope, fingerprint) 相同的旧生成尝试；没有则 None。"""
    rows = conn.execute(
        f"SELECT o.kind, o.scope, o.fingerprint FROM {_ATTEMPTS} o JOIN {_ATTEMPTS} n"
        " ON n.kind = o.kind AND n.fingerprint = o.fingerprint"
        " AND n.scope = :new || substr(o.scope, length(:old) + 1)"
        f" WHERE {_ATTEMPT_MATCH.format(a='o.', k='old')}"
        " ORDER BY o.kind, o.scope, o.fingerprint",
        {"old": old_key, "new": new_key},
    ).fetchall()
    if not rows:
        return None
    return _item(
        "duplicate_attempt",
        _ATTEMPTS,
        new_key,
        old_key=old_key,
        action="目标已有相同 (kind, scope, fingerprint) 的生成尝试：删除旧行，保留目标行",
        count=len(rows),
        sample=[
            {"kind": r[0], "scope": r[1], "fingerprint": r[2]} for r in rows[:_SAMPLE_LIMIT]
        ],
    )


def _channel_merge(conn: sqlite3.Connection, old_key: str, new_key: str) -> dict[str, Any] | None:
    """新旧 channels 行都存在时的合并方案；否则 None。"""
    active = {
        str(row[0]): row[1]
        for row in conn.execute(
            "SELECT key, COALESCE(last_active, 0) FROM channels WHERE key IN (?, ?)",
            (old_key, new_key),
        )
    }
    if old_key not in active or new_key not in active:
        return None
    return _item(
        "channels_merge",
        "channels",
        new_key,
        old_key=old_key,
        action="目标 channels 行已存在：last_active 取较大值，保留新行，删除旧行",
        old_last_active=active[old_key],
        new_last_active=active[new_key],
        last_active=max(active[old_key], active[new_key]),
    )


def plan_rewrite(conn: sqlite3.Connection, old_key: str, new_key: str) -> dict[str, Any]:
    """只读：统计待改写行数并找出冲突。

    返回 ``{"mapping", "rows", "target_rows", "conflicts", "resolutions",
    "missing_tables", "blocked"}``。``conflicts`` 只含会中止改写的项，
    ``blocked == bool(conflicts)``；可自动处理的情况（channels 合并、kv 同值去重、
    生成尝试去重）记在 ``resolutions``。
    """
    ((old_key, new_key),) = _validate_mapping([(old_key, new_key)])
    tables, missing = _tables(conn)
    rows = {table: _count(conn, table, old_key) for table in tables}
    target_rows = {table: _count(conn, table, new_key) for table in tables}
    conflicts: list[dict[str, Any]] = []
    resolutions: list[dict[str, Any]] = []

    # 迁移窗口要求目标通道是干净的：旧通道还有消息、目标通道也已有消息时，改写会把两段
    # 历史并成一段 → 中止报告，不强行合并。（旧通道已改写完的空跑不触发。）
    if rows["messages"] and target_rows["messages"]:
        conflicts.append(
            _item(
                "message_history_merge",
                "messages",
                new_key,
                old_key=old_key,
                reason="旧通道尚有消息、目标通道也已有消息：改写会把两段历史并在一起，不强行合并",
                old_count=rows["messages"],
                target_count=target_rows["messages"],
            )
        )
    for table in _UNIQUE_KEYS:
        conflict = _unique_conflict(conn, table, old_key, new_key)
        if conflict:
            conflicts.append(conflict)
    for resolution in (
        _channel_merge(conn, old_key, new_key),
        _attempt_duplicates(conn, old_key, new_key),
    ):
        if resolution:
            resolutions.append(resolution)

    moves = _kv_moves(conn, old_key, new_key)
    rows["kv"] = len(moves)
    target_rows["kv"] = sum(
        conn.execute("SELECT COUNT(*) FROM kv WHERE key=?", (prefix + new_key,)).fetchone()[0]
        for prefix in KV_PREFIXES
    )
    for old_kv, new_kv, state, value in moves:
        if state == "conflict":
            conflicts.append(
                _item(
                    "kv_conflict",
                    "kv",
                    new_kv,
                    old_key=old_kv,
                    reason="目标 kv 已存在且值不同：不覆盖、不改写",
                )
            )
        elif state == "duplicate":
            resolutions.append(_kv_duplicate(old_kv, new_kv, value))

    return {
        "mapping": [[old_key, new_key]],
        "rows": rows,
        "target_rows": target_rows,
        "conflicts": conflicts,
        "resolutions": resolutions,
        "missing_tables": missing,
        "blocked": bool(conflicts),
    }


def _execute(conn: sqlite3.Connection, table: str, key: str, sql: str, params: Any) -> int:
    """执行一条写语句并返回影响行数；数据库约束是冲突预检之外的最后一道闸。"""
    try:
        return conn.execute(sql, params).rowcount
    except sqlite3.IntegrityError as exc:
        raise MigrationConflict(
            [_item("constraint_violation", table, key, reason=f"写入违反数据库约束：{exc}")]
        ) from exc


def _rewrite(
    conn: sqlite3.Connection,
    old_key: str,
    new_key: str,
    updated: dict[str, int],
    resolutions: list[dict[str, Any]],
) -> None:
    platform, channel_type, channel_id = _split_key(new_key)
    for table in _tables(conn)[0]:
        column = CHANNEL_COLUMNS[table]
        if table == "channels":
            merge = _channel_merge(conn, old_key, new_key)
            if merge:
                _execute(
                    conn,
                    table,
                    new_key,
                    "UPDATE channels SET last_active=? WHERE key=?",
                    (merge["last_active"], new_key),
                )
                count = _execute(
                    conn, table, new_key, "DELETE FROM channels WHERE key=?", (old_key,)
                )
                resolutions.append(merge)
            else:
                count = _execute(
                    conn,
                    table,
                    new_key,
                    "UPDATE channels SET key=?, platform=?, channel_type=?, channel_id=?"
                    " WHERE key=?",
                    (new_key, platform, channel_type, channel_id, old_key),
                )
        elif table == "approvals":
            count = _execute(
                conn,
                table,
                new_key,
                "UPDATE approvals SET channel_key=?, platform=? WHERE channel_key=?",
                (new_key, platform, old_key),
            )
        elif table == _ATTEMPTS:
            params = {"old": old_key, "new": new_key}
            match = _ATTEMPT_MATCH.format(a="", k="old")
            new_scope = f":new || substr({_ATTEMPTS}.scope, length(:old) + 1)"
            count = 0
            duplicates = _attempt_duplicates(conn, old_key, new_key)
            if duplicates:
                count = _execute(
                    conn,
                    table,
                    new_key,
                    f"DELETE FROM {_ATTEMPTS} WHERE {match} AND EXISTS ("
                    f"SELECT 1 FROM {_ATTEMPTS} n WHERE n.kind = {_ATTEMPTS}.kind"
                    f" AND n.fingerprint = {_ATTEMPTS}.fingerprint AND n.scope = {new_scope})",
                    params,
                )
                resolutions.append(duplicates)
            count += _execute(
                conn,
                table,
                new_key,
                f"UPDATE {_ATTEMPTS} SET scope = {new_scope} WHERE {match}",
                params,
            )
        else:
            count = _execute(
                conn,
                table,
                new_key,
                f"UPDATE {table} SET {column}=? WHERE {column}=?",
                (new_key, old_key),
            )
        updated[table] = updated.get(table, 0) + count

    moved = 0
    for old_kv, new_kv, state, value in _kv_moves(conn, old_key, new_key):
        if state == "duplicate":
            moved += _execute(conn, "kv", new_kv, "DELETE FROM kv WHERE key=?", (old_kv,))
            resolutions.append(_kv_duplicate(old_kv, new_kv, value))
        else:
            # state == "conflict" 时主键约束会拒绝这条 UPDATE
            moved += _execute(
                conn, "kv", new_kv, "UPDATE kv SET key=? WHERE key=?", (new_kv, old_kv)
            )
    updated["kv"] = updated.get("kv", 0) + moved


def apply_rewrite(conn: sqlite3.Connection, mapping: Iterable[tuple[str, str]]) -> dict[str, Any]:
    """单事务改写。任何不可安全处理的冲突 → 抛 ``MigrationConflict``，整体回滚。

    返回 ``{"mapping", "updated": {表: 行数}, "resolutions": [...]}``。
    """
    pairs = _validate_mapping(mapping)
    updated: dict[str, int] = {}
    resolutions: list[dict[str, Any]] = []
    with conn:
        if not conn.in_transaction:
            # 先拿写锁：冲突预检与改写看到的是同一份数据，运行中的进程插不进来
            conn.execute("BEGIN IMMEDIATE")
        conflicts = [c for old, new in pairs for c in plan_rewrite(conn, old, new)["conflicts"]]
        if conflicts:
            raise MigrationConflict(conflicts)
        for old, new in pairs:
            _rewrite(conn, old, new, updated, resolutions)
    return {
        "mapping": [list(pair) for pair in pairs],
        "updated": updated,
        "resolutions": resolutions,
    }


def write_manifest(path: str | os.PathLike[str], report: dict[str, Any]) -> None:
    """把运行报告连同时间戳写成 JSON。临时文件 + ``os.replace`` 原子落盘。"""
    target = Path(path)
    payload = {
        "tool": "migrate_napcat_to_qqbot",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **report,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate_napcat_to_qqbot.py",
        description="把通道级数据从旧通道键改写到新通道键。"
        "默认 dry-run（只读）；加 --apply 才写库。",
    )
    parser.add_argument(
        "--db",
        required=True,
        help="目标 SQLite 库路径（必填；工具没有生产路径默认值，也不会猜）",
    )
    parser.add_argument("--old", help="旧通道键，如 qq:private:<QQ号>（与 --new 成对）")
    parser.add_argument("--new", help="新通道键，如 qqbot:private:<openid>（与 --old 成对）")
    parser.add_argument(
        "--map",
        action="append",
        default=[],
        metavar="OLD=NEW",
        help="一组 旧键=新键，可重复；按第一个 '=' 切分",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只读演练（默认行为）")
    mode.add_argument("--apply", action="store_true", help="真正写库（单事务）")
    parser.add_argument(
        "--manifest",
        default=None,
        metavar="PATH",
        help="把本次运行报告写成 JSON（可选；dry-run 与 apply 都可写）",
    )
    return parser


def _mapping_from_args(args: argparse.Namespace) -> list[tuple[str, str]]:
    if (args.old is None) != (args.new is None):
        raise ValueError("--old 与 --new 必须成对给出")
    pairs: list[tuple[str, str]] = []
    if args.old is not None:
        pairs.append((args.old, args.new))
    for entry in args.map:
        old, sep, new = entry.partition("=")
        if not sep:
            raise ValueError(f"--map 需要 'old=new' 形式：{entry!r}")
        pairs.append((old.strip(), new.strip()))
    if not pairs:
        raise ValueError("必须给出 --old/--new 或至少一个 --map")
    return _validate_mapping(pairs)


def _run(path: Path, mapping: list[tuple[str, str]], *, apply: bool) -> dict[str, Any]:
    if apply:
        conn = sqlite3.connect(path, timeout=30)
    else:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        plans = [plan_rewrite(conn, old, new) for old, new in mapping]
        rows: dict[str, int] = {}
        target_rows: dict[str, int] = {}
        for plan in plans:
            for total, part in ((rows, plan["rows"]), (target_rows, plan["target_rows"])):
                for name, count in part.items():
                    total[name] = total.get(name, 0) + count
        report: dict[str, Any] = {
            "mode": "apply" if apply else "dry-run",
            "db": str(path),
            "mapping": [list(pair) for pair in mapping],
            "rows": rows,
            "target_rows": target_rows,
            "conflicts": [c for plan in plans for c in plan["conflicts"]],
            "resolutions": [r for plan in plans for r in plan["resolutions"]],
            "missing_tables": plans[0]["missing_tables"],
            "blocked": any(plan["blocked"] for plan in plans),
            "applied": False,
        }
        if apply and not report["blocked"]:
            try:
                result = apply_rewrite(conn, mapping)
            except MigrationConflict as exc:
                report["conflicts"] = exc.conflicts
                report["blocked"] = True
            else:
                report["updated"] = result["updated"]
                report["resolutions"] = result["resolutions"]
                report["applied"] = True
        return report
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        mapping = _mapping_from_args(args)
    except ValueError as exc:
        print(f"[FATAL] {exc}", file=sys.stderr)
        return 2
    path = Path(args.db)
    if not path.is_file():
        print(f"[FATAL] 库文件不存在：{path}", file=sys.stderr)
        return 2
    try:
        report = _run(path, mapping, apply=args.apply)
    except sqlite3.Error as exc:
        print(f"[FATAL] 数据库错误，未提交任何改动：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.manifest:
        write_manifest(args.manifest, report)
        print(f"[manifest] {args.manifest}", file=sys.stderr)
    if report["blocked"]:
        print("[BLOCKED] 存在冲突，未写入任何改动；处理 conflicts 后重试", file=sys.stderr)
        return 1
    if not args.apply:
        print("[dry-run] 未写库；确认无冲突后加 --apply 执行", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
