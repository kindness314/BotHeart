"""可校验 SQLite 在线热备与离线恢复验证工具（Phase 0 基线）。

特性：
- 使用 SQLite Online Backup API（`sqlite3.Connection.backup`），安全支持 WAL 模式并发读写；
- 对备份副本执行完整 `PRAGMA integrity_check` 与 `PRAGMA foreign_key_check`；
- 原子落盘 `.sqlite3` 与伴生 `.manifest.json`（含 SHA-256、schema 版本与时间戳），失败时不留残片；
- 提供离线校验 `verify_sqlite_backup()`，在迁移/恢复前硬性验证哈希与数据库完整性。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class BackupReceipt:
    backup_file: str
    manifest_file: str
    schema_version: int
    size_bytes: int
    sha256: str
    integrity_ok: bool
    foreign_key_violations: int
    created_at: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def manifest_path_for(backup_path: Path) -> Path:
    return backup_path.with_suffix(backup_path.suffix + ".manifest.json")


def _inspect_sqlite_file(path: Path) -> tuple[int, bool, int]:
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"SQLite 备份文件不存在或为空：{path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10.0)) as conn:
        schema_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        ic_rows = conn.execute("PRAGMA integrity_check").fetchall()
        ic_ok = ic_rows == [("ok",)]
        fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
        return schema_ver, ic_ok, len(fk_rows)


def create_verified_backup(
    source_db: Path,
    target_dir: Path,
    *,
    filename: str | None = None,
    pages_per_step: int = 256,
) -> BackupReceipt:
    """使用 SQLite Backup API 生成原子热备，并完成完整性校验与 SHA-256 清单落盘。"""
    src = source_db.resolve()
    if not src.is_file():
        raise FileNotFoundError(f"源数据库不存在：{src}")
    target_dir.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_name = filename or f"botheart-verified-{stamp}.sqlite3"
    final_path = (target_dir / out_name).resolve()
    final_manifest = manifest_path_for(final_path)

    fd, tmp_name = tempfile.mkstemp(prefix=".bh-bak-", suffix=".sqlite3", dir=str(target_dir))
    os.close(fd)
    tmp_path = Path(tmp_name)

    m_fd, tmp_m_name = tempfile.mkstemp(prefix=".bh-man-", suffix=".json", dir=str(target_dir))
    os.close(m_fd)
    tmp_manifest = Path(tmp_m_name)

    try:
        src_uri = src.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(src_uri, uri=True, timeout=15.0)) as reader:
            with closing(sqlite3.connect(str(tmp_path), timeout=15.0)) as writer:
                reader.backup(writer, pages=max(16, int(pages_per_step)))
                writer.commit()

        schema_ver, ic_ok, fk_count = _inspect_sqlite_file(tmp_path)
        if not ic_ok:
            raise RuntimeError("备份副本 PRAGMA integrity_check 失败，已中止发布")

        digest = _sha256_file(tmp_path)
        size_b = tmp_path.stat().st_size
        receipt = BackupReceipt(
            backup_file=str(final_path),
            manifest_file=str(final_manifest),
            schema_version=schema_ver,
            size_bytes=size_b,
            sha256=digest,
            integrity_ok=True,
            foreign_key_violations=fk_count,
            created_at=int(time.time()),
        )
        tmp_manifest.write_text(json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, final_path)
        os.replace(tmp_manifest, final_manifest)
        return receipt
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        tmp_manifest.unlink(missing_ok=True)
        raise


def verify_sqlite_backup(
    backup_path: Path,
    *,
    expected_sha256: str | None = None,
    require_manifest: bool = False,
) -> BackupReceipt:
    """离线校验 SQLite 备份文件：验证 SHA-256、PRAGMA integrity_check 与外键状态。"""
    bp = backup_path.resolve()
    if not bp.is_file():
        raise FileNotFoundError(f"备份文件不存在：{bp}")

    mpath = manifest_path_for(bp)
    manifest_data: dict[str, Any] | None = None
    if mpath.is_file():
        manifest_data = json.loads(mpath.read_text(encoding="utf-8"))
    elif require_manifest:
        raise FileNotFoundError(f"缺少备份校验清单：{mpath}")

    actual_sha = _sha256_file(bp)
    if expected_sha256 is not None:
        exp_clean = str(expected_sha256).strip().lower()
        if not exp_clean or actual_sha.lower() != exp_clean:
            raise RuntimeError(f"备份文件 SHA-256 校验失败：期望 {expected_sha256!r}，实际 {actual_sha}")
    elif require_manifest or manifest_data is not None:
        raw_sha = manifest_data.get("sha256") if isinstance(manifest_data, dict) else None
        target_sha = str(raw_sha or "").strip().lower()
        if len(target_sha) != 64 or any(c not in "0123456789abcdef" for c in target_sha):
            raise RuntimeError("备份校验清单缺少有效的 64 位 SHA-256 字段")
        if actual_sha.lower() != target_sha:
            raise RuntimeError(f"备份文件 SHA-256 校验失败：期望 {target_sha}，实际 {actual_sha}")

    schema_ver, ic_ok, fk_count = _inspect_sqlite_file(bp)
    if not ic_ok:
        raise RuntimeError("备份文件 PRAGMA integrity_check 未通过")

    return BackupReceipt(
        backup_file=str(bp),
        manifest_file=str(mpath) if mpath.is_file() else "",
        schema_version=schema_ver,
        size_bytes=bp.stat().st_size,
        sha256=actual_sha,
        integrity_ok=True,
        foreign_key_violations=fk_count,
        created_at=int((manifest_data or {}).get("created_at") or bp.stat().st_mtime),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BotHeart SQLite 可校验热备与离线验证")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bak = sub.add_parser("backup", help="对源 SQLite 数据库创建并校验在线热备")
    p_bak.add_argument("source_db", type=Path)
    p_bak.add_argument("target_dir", type=Path)
    p_bak.add_argument("--filename", default=None)

    p_ver = sub.add_parser("verify", help="离线校验 SQLite 备份文件及 SHA-256 清单")
    p_ver.add_argument("backup_file", type=Path)
    p_ver.add_argument("--require-manifest", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "backup":
            receipt = create_verified_backup(args.source_db, args.target_dir, filename=args.filename)
        else:
            receipt = verify_sqlite_backup(args.backup_file, require_manifest=args.require_manifest)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, **receipt.to_dict()}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
