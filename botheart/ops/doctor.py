"""BotHeart 只读常驻诊断工具（botheart doctor）。

Phase 0 基础版：覆盖 runtime / storage / config / extensions / desktop_security 检查域，
输出稳定结果等级（PASS / WARN / FAIL / SKIP）与机器可读 JSON 报告，绝不输出任何密钥明文。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from botheart.ops.state_inventory import collect_state_inventory, inspect_env_sources, parse_env_file_keys

Level = Literal["PASS", "WARN", "FAIL", "SKIP"]

_MIN_DISK_FAIL_BYTES = 512 * 1024 * 1024
_MIN_DISK_WARN_BYTES = 2 * 1024 * 1024 * 1024


@dataclass(frozen=True)
class CheckResult:
    domain: str
    code: str
    level: Level
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DoctorReport:
    schema_version: int
    mode: str
    generated_at: int
    overall: Level
    counts: dict[str, int]
    checks: list[CheckResult]
    env_sources: dict[str, Any]
    state_inventory: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "mode": self.mode,
            "generated_at": self.generated_at,
            "overall": self.overall,
            "counts": dict(self.counts),
            "checks": [c.to_dict() for c in self.checks],
            "env_sources": self.env_sources,
            "state_inventory": self.state_inventory,
        }


def _check_sqlite_readonly(db_path: Path) -> tuple[Level, str, dict[str, Any]]:
    if not db_path.exists():
        return "WARN", f"主数据库尚未创建：{db_path}", {"exists": False}
    try:
        size = db_path.stat().st_size
    except OSError as exc:
        return "FAIL", f"无法读取数据库文件信息：{exc}", {"exists": True}
    if size == 0:
        return "FAIL", "主数据库文件为空（0 字节）", {"exists": True, "size_bytes": 0}

    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            user_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            jmode = str(conn.execute("PRAGMA journal_mode").fetchone()[0] or "").lower()
            ic_rows = conn.execute("PRAGMA integrity_check").fetchall()
            ic_ok = ic_rows == [("ok",)]
            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            fk_count = len(fk_rows)
    except (sqlite3.Error, OSError) as exc:
        return "FAIL", f"SQLite 只读健康检查异常：{exc}", {"exists": True, "size_bytes": size}

    details = {
        "exists": True,
        "size_bytes": size,
        "schema_version": user_ver,
        "journal_mode": jmode,
        "integrity_ok": ic_ok,
        "foreign_key_violations": fk_count,
    }
    if not ic_ok:
        return "FAIL", "SQLite PRAGMA integrity_check 未通过", details
    if fk_count > 0:
        return "WARN", f"SQLite 存在 {fk_count} 条外键一致性告警（schema v{user_ver}）", details
    return "PASS", f"SQLite 完整健康（schema v{user_ver}，journal={jmode}，{size} 字节）", details


def run_doctor(
    *,
    repo_root: Path | None = None,
    data_dir: Path | None = None,
    extra_plugins_dir: Path | None = None,
    pre_export: bool = False,
    post_import: bool = False,
) -> DoctorReport:
    """执行只读系统体检，返回结构化报告。"""
    root = (repo_root or Path.cwd()).resolve()
    env_info = inspect_env_sources(root)
    root_kv = parse_env_file_keys(root / ".env")

    if data_dir is None:
        raw_dd = os.environ.get("BOTHEART_DATA_DIR") or root_kv.get("BOTHEART_DATA_DIR") or "data"
        dd = Path(raw_dd)
        if not dd.is_absolute():
            dd = (root / dd).resolve()
    else:
        dd = data_dir.resolve()

    if extra_plugins_dir is None:
        raw_ext = os.environ.get("BOTHEART_EXTRA_PLUGINS_DIR") or root_kv.get("BOTHEART_EXTRA_PLUGINS_DIR") or ""
        if raw_ext.strip():
            ext_dir = Path(raw_ext.strip())
            if not ext_dir.is_absolute():
                ext_dir = (root / ext_dir).resolve()
        else:
            ext_dir = dd / "extensions"
    else:
        ext_dir = extra_plugins_dir.resolve()

    checks: list[CheckResult] = []

    # 1. runtime
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 11)
    checks.append(
        CheckResult(
            domain="runtime",
            code="RUNTIME_PYTHON",
            level="PASS" if py_ok else "WARN",
            summary=f"Python {py_ver} ({platform.system()} {platform.machine()})",
            details={"python": py_ver, "system": platform.system(), "machine": platform.machine()},
        )
    )

    # 2. storage: data_dir + disk + sqlite + backups
    if dd.is_dir():
        writable = os.access(dd, os.W_OK)
        checks.append(
            CheckResult(
                domain="storage",
                code="STORAGE_DATA_DIR",
                level="PASS" if writable else "FAIL",
                summary=f"数据目录可用（可写={writable}）：{dd}",
                details={"path": str(dd), "writable": writable},
            )
        )
        probe_disk = dd
    else:
        checks.append(
            CheckResult(
                domain="storage",
                code="STORAGE_DATA_DIR",
                level="FAIL" if pre_export else "WARN",
                summary=f"数据目录不存在：{dd}",
                details={"path": str(dd), "writable": False},
            )
        )
        probe_disk = root if root.exists() else Path.cwd()

    try:
        usage = shutil.disk_usage(probe_disk)
        free_b = usage.free
        db_size = (dd / "botheart.db").stat().st_size if (dd / "botheart.db").is_file() else 0
        min_fail = max(_MIN_DISK_FAIL_BYTES, db_size * 3 if pre_export else 0)
        if free_b < min_fail:
            d_lvl: Level = "FAIL"
            d_msg = f"磁盘剩余空间不足（仅 {free_b // (1024 * 1024)} MiB）"
        elif free_b < _MIN_DISK_WARN_BYTES:
            d_lvl = "WARN"
            d_msg = f"磁盘剩余空间偏紧（{free_b // (1024 * 1024)} MiB）"
        else:
            d_lvl = "PASS"
            d_msg = f"磁盘空间充足（剩余 {free_b / (1024 ** 3):.1f} GiB）"
        checks.append(
            CheckResult(
                domain="storage",
                code="STORAGE_DISK_SPACE",
                level=d_lvl,
                summary=d_msg,
                details={"free_bytes": free_b, "total_bytes": usage.total},
            )
        )
    except OSError as exc:
        checks.append(
            CheckResult(
                domain="storage",
                code="STORAGE_DISK_SPACE",
                level="WARN",
                summary=f"无法读取磁盘空间：{exc}",
            )
        )

    db_path = dd / "botheart.db"
    sql_lvl, sql_msg, sql_det = _check_sqlite_readonly(db_path)
    if (pre_export or post_import) and not db_path.exists():
        sql_lvl = "FAIL"
    checks.append(
        CheckResult(
            domain="storage",
            code="STORAGE_SQLITE_HEALTH",
            level=sql_lvl,
            summary=sql_msg,
            details=sql_det,
        )
    )

    nodes_path = dd / "nodes.json"
    if nodes_path.is_file():
        try:
            n_raw = json.loads(nodes_path.read_text(encoding="utf-8"))
            n_list = n_raw.get("nodes") if isinstance(n_raw, dict) else None
            if not isinstance(n_list, list):
                raise ValueError("nodes 字段缺失或非数组")
            checks.append(
                CheckResult(
                    domain="nodes",
                    code="NODES_REGISTRY",
                    level="PASS",
                    summary=f"分支节点注册表有效（已登记 {len(n_list)} 台节点）",
                    details={"count": len(n_list)},
                )
            )
        except Exception as exc:
            checks.append(
                CheckResult(
                    domain="nodes",
                    code="NODES_REGISTRY",
                    level="FAIL",
                    summary=f"分支节点注册表损坏：{exc}",
                )
            )
    else:
        checks.append(
            CheckResult(
                domain="nodes",
                code="NODES_REGISTRY",
                level="SKIP",
                summary="尚未创建 data/nodes.json（无已登记分支节点）",
            )
        )

    backup_dir = dd / "backups"
    snaps = sorted(backup_dir.glob("*.sqlite3"), key=lambda p: p.stat().st_mtime, reverse=True) if backup_dir.is_dir() else []
    if snaps:
        latest = snaps[0]
        age_h = max(0.0, (time.time() - latest.stat().st_mtime) / 3600.0)
        checks.append(
            CheckResult(
                domain="storage",
                code="STORAGE_SQLITE_BACKUP",
                level="PASS" if age_h <= 48 else "WARN",
                summary=f"发现 {len(snaps)} 份 SQLite 备份，最新 {latest.name}（{age_h:.1f} 小时前）",
                details={"count": len(snaps), "latest": latest.name, "age_hours": round(age_h, 2)},
            )
        )
    else:
        checks.append(
            CheckResult(
                domain="storage",
                code="STORAGE_SQLITE_BACKUP",
                level="WARN",
                summary="尚未在 data/backups/ 发现 SQLite 快照，建议定期热备",
                details={"count": 0},
            )
        )

    # 3. config
    if env_info["conflicts"]:
        checks.append(
            CheckResult(
                domain="config",
                code="CONFIG_ENV_CONFLICT",
                level="WARN",
                summary=f".env 与 docker/.env 存在 {len(env_info['conflicts'])} 个同名不同值键",
                details={"conflict_keys": [c["key"] for c in env_info["conflicts"]]},
            )
        )
    else:
        checks.append(
            CheckResult(
                domain="config",
                code="CONFIG_ENV_CONFLICT",
                level="PASS",
                summary=".env 与 docker/.env 无键冲突",
                details={"conflict_keys": []},
            )
        )

    admin_tok = (os.environ.get("BOTHEART_ADMIN_TOKEN") or root_kv.get("BOTHEART_ADMIN_TOKEN") or "").strip()
    if not admin_tok:
        tok_lvl: Level = "WARN"
        tok_msg = "未配置 BOTHEART_ADMIN_TOKEN（面板将处于无鉴权状态，仅限可信回环）"
    elif len(admin_tok) < 16:
        tok_lvl = "WARN"
        tok_msg = "BOTHEART_ADMIN_TOKEN 长度偏短（建议 >= 16 字符）"
    else:
        tok_lvl = "PASS"
        tok_msg = "BOTHEART_ADMIN_TOKEN 已配置且长度满足基线"
    checks.append(
        CheckResult(
            domain="config",
            code="CONFIG_ADMIN_TOKEN",
            level=tok_lvl,
            summary=tok_msg,
            details={"configured": bool(admin_tok), "length_ok": len(admin_tok) >= 16},
        )
    )

    owner_binding = (os.environ.get("BOTHEART_OWNER_BINDING") or root_kv.get("BOTHEART_OWNER_BINDING") or "").strip()
    checks.append(
        CheckResult(
            domain="config",
            code="CONFIG_OWNER_BINDING",
            level="PASS" if owner_binding else "WARN",
            summary="已配置 BOTHEART_OWNER_BINDING" if owner_binding else "未配置 BOTHEART_OWNER_BINDING（仅依赖数据库已有绑定）",
            details={"configured": bool(owner_binding)},
        )
    )

    # 4. extensions
    if ext_dir.is_dir():
        ext_entries = sorted(
            p.name for p in ext_dir.iterdir() if p.is_dir() and not p.name.startswith((".", "__"))
        )
        checks.append(
            CheckResult(
                domain="extensions",
                code="EXTENSIONS_EXTRA_DIR",
                level="PASS",
                summary=f"外部扩展目录就绪（发现 {len(ext_entries)} 个目录）：{ext_dir}",
                details={"path": str(ext_dir), "count": len(ext_entries), "names": ext_entries},
            )
        )
    else:
        checks.append(
            CheckResult(
                domain="extensions",
                code="EXTENSIONS_EXTRA_DIR",
                level="SKIP",
                summary=f"未挂载外部扩展目录（{ext_dir} 不存在）",
                details={"path": str(ext_dir), "count": 0},
            )
        )

    # 5. desktop_security (Phase 0 基线审计项 -> 为 Phase 2 留痕)
    desktop_app = root / "desktop" / "desktop_app.py"
    if desktop_app.is_file():
        src = desktop_app.read_text(encoding="utf-8", errors="replace")
        has_ls_token = "localStorage.setItem('botheart_admin_token'" in src
        checks.append(
            CheckResult(
                domain="security",
                code="DESKTOP_BRIDGE_TOKEN_BASELINE",
                level="WARN" if has_ls_token else "PASS",
                summary=(
                    "检测到 Desktop 仍通过 localStorage 注入管理员令牌（已登记为 Phase 2 P0 整改项）"
                    if has_ls_token
                    else "Desktop 未向页面 localStorage 注入管理员令牌"
                ),
                details={"localstorage_token_injection": has_ls_token},
            )
        )
    else:
        checks.append(
            CheckResult(
                domain="security",
                code="DESKTOP_BRIDGE_TOKEN_BASELINE",
                level="SKIP",
                summary="当前运行目录不含 desktop/desktop_app.py（纯服务端容器环境）",
            )
        )

    counts = {"PASS": 0, "WARN": 0, "FAIL": 0, "SKIP": 0}
    for c in checks:
        counts[c.level] += 1
    if counts["FAIL"] > 0:
        overall: Level = "FAIL"
    elif counts["WARN"] > 0:
        overall = "WARN"
    else:
        overall = "PASS"

    mode_name = "pre-export" if pre_export else ("post-import" if post_import else "standard")
    inventory = [item.to_dict() for item in collect_state_inventory(root, dd, ext_dir)]
    return DoctorReport(
        schema_version=1,
        mode=mode_name,
        generated_at=int(time.time()),
        overall=overall,
        counts=counts,
        checks=checks,
        env_sources=env_info,
        state_inventory=inventory,
    )


def format_doctor_text(report: DoctorReport) -> str:
    lines = [
        f"BotHeart Doctor (v{report.schema_version}, mode={report.mode}) — 总体状态: {report.overall}",
        f"统计: PASS={report.counts['PASS']}  WARN={report.counts['WARN']}  FAIL={report.counts['FAIL']}  SKIP={report.counts['SKIP']}",
        "",
    ]
    for c in report.checks:
        lines.append(f"[{c.level:<4}] {c.domain}.{c.code}: {c.summary}")
    lines.append("")
    lines.append("持久状态与外部依赖盘点:")
    for item in report.state_inventory:
        mark = "存在" if item["exists"] else "未创建/外部"
        sec = "含密钥" if item["contains_secrets"] else "无密钥"
        lines.append(f"  - {item['id']} [{item['category']} | {sec} | {mark}] -> {item['migration_policy']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BotHeart 只读系统体检与持久化状态盘点")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON 报告")
    parser.add_argument("--pre-export", action="store_true", help="启用导出前严格校验模式")
    parser.add_argument("--post-import", action="store_true", help="启用恢复后严格验收模式")
    parser.add_argument("--root", type=Path, default=None, help="项目根目录（默认当前目录）")
    parser.add_argument("--data-dir", type=Path, default=None, help="覆盖数据目录路径")
    args = parser.parse_args(argv)

    report = run_doctor(
        repo_root=args.root,
        data_dir=args.data_dir,
        pre_export=args.pre_export,
        post_import=args.post_import,
    )
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_doctor_text(report))
    return 1 if report.overall == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
