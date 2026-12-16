"""BotHeart 整机便携迁移与灾难恢复工具（Phase 4：认证加密 .bhpack 包）。

核心安全与一致性保证：
- 认证加密：AES-256-GCM + PBKDF2-HMAC-SHA256（600,000 次迭代），头部作 AAD 认证防篡改；
  口令仅从环境变量（--passphrase-env）或交互 getpass 获取，严禁出现在命令行参数或日志；
- SQLite 一致性：通过 SQLite Online Backup API 导出并强制执行 PRAGMA integrity_check；
- 强安全解包：拒绝路径穿越（.. / 绝对路径）、符号链接、硬链接、设备文件与超额解压炸弹；
- 四步隔离恢复：预检（--check）→ 隔离解包（默认拒绝覆盖非空目录）→ 全量校验 → 显式切换。
"""
from __future__ import annotations

import argparse
import getpass
import gzip
import hashlib
import io
import json
import os
import platform
import secrets
import shutil
import tarfile
import tempfile
import time
import unicodedata
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from botheart.ops.sqlite_backup import create_verified_backup, verify_sqlite_backup

_MAGIC = b"BHPK\x01"
_SALT_LEN = 16
_NONCE_LEN = 12
_PBKDF2_ITERS = 600_000
_FORMAT_VERSION = 1
_MAX_EXTRACT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB 解压上限防炸弹
_MAX_EXTRACT_MEMBERS = 20_000
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


class _LimitedReadStream:
    """有界解压流包装：防止 gzip 炸弹在 tar 扫描阶段耗尽内存或磁盘。"""

    def __init__(self, stream: Any, max_bytes: int) -> None:
        self._stream = stream
        self._max_bytes = max_bytes
        self._read_bytes = 0

    def read(self, size: int = -1) -> bytes:
        remaining = self._max_bytes - self._read_bytes + 1
        if remaining <= 0:
            raise ValueError("迁移包解压流超出安全上限")
        req_size = remaining if (size is None or size < 0) else min(int(size), remaining)
        chunk = self._stream.read(req_size)
        if chunk:
            self._read_bytes += len(chunk)
            if self._read_bytes > self._max_bytes:
                raise ValueError("迁移包解压流超出安全上限")
        return chunk

    def close(self) -> None:
        self._stream.close()


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    if not passphrase or len(passphrase) < 8:
        raise ValueError("迁移加密口令长度至少需要 8 个字符")
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_PBKDF2_ITERS,
    )
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt_bundle_bytes(plaintext: bytes, passphrase: str) -> bytes:
    salt = secrets.token_bytes(_SALT_LEN)
    nonce = secrets.token_bytes(_NONCE_LEN)
    header = _MAGIC + salt + nonce
    key = _derive_key(passphrase, salt)
    ct = AESGCM(key).encrypt(nonce, plaintext, header)
    return header + ct


def decrypt_bundle_bytes(blob: bytes, passphrase: str) -> bytes:
    min_len = len(_MAGIC) + _SALT_LEN + _NONCE_LEN + 16
    if len(blob) < min_len or not blob.startswith(_MAGIC):
        raise ValueError("无效的 .bhpack 迁移包格式（魔数或长度不合法）")
    offset = len(_MAGIC)
    salt = blob[offset : offset + _SALT_LEN]
    offset += _SALT_LEN
    nonce = blob[offset : offset + _NONCE_LEN]
    offset += _NONCE_LEN
    header = blob[:offset]
    ct = blob[offset:]
    key = _derive_key(passphrase, salt)
    try:
        return AESGCM(key).decrypt(nonce, ct, header)
    except InvalidTag as exc:
        raise ValueError("迁移包解密或认证校验失败（口令错误或文件已被篡改）") from exc


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _try_qdrant_snapshot(qdrant_url: str, collection: str, out_dir: Path) -> dict[str, Any]:
    """尝试通过 Qdrant 官方 HTTP API 导出集合快照；不可达时显式标注可重建而非静默忽略。"""
    import re as _re
    from urllib.parse import quote as _quote, urlsplit as _urlsplit

    base = (qdrant_url or "").strip().rstrip("/")
    col = (collection or "").strip()
    if not base or not col:
        return {"status": "skipped", "reason": "qdrant_not_configured"}
    parsed = _urlsplit(base)
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return {"status": "rebuildable_only", "collection": col, "reason": "非法 Qdrant URL 格式"}
    col_stem = col.rstrip(" .").split(".", 1)[0].upper()
    if not _re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", col) or col in (".", "..") or col_stem in _WINDOWS_RESERVED_NAMES:
        return {"status": "rebuildable_only", "collection": col, "reason": "非法 Qdrant 集合名"}

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise ValueError("Qdrant 快照接口禁止 HTTP 重定向")

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    max_snap_bytes = 512 * 1024 * 1024
    try:
        req = urllib.request.Request(f"{base}/collections/{_quote(col, safe='')}/snapshots", method="POST")
        with opener.open(req, timeout=15) as r:
            res = json.loads(r.read(1024 * 1024).decode("utf-8"))
        snap_name = str((res.get("result") or {}).get("name") or "").strip()
        if not snap_name or "/" in snap_name or "\\" in snap_name or ".." in snap_name:
            return {"status": "skipped", "reason": "empty_or_invalid_snapshot_name"}
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"{col}.snapshot"
        written = 0
        with opener.open(f"{base}/collections/{_quote(col, safe='')}/snapshots/{_quote(snap_name, safe='')}", timeout=30) as r:
            with out_file.open("wb") as f:
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_snap_bytes:
                        raise ValueError("Qdrant 快照超过 512 MiB 上限")
                    f.write(chunk)
        return {
            "status": "captured",
            "collection": col,
            "snapshot_name": snap_name,
            "file": f"vectors/{col}.snapshot",
            "size_bytes": out_file.stat().st_size,
        }
    except Exception as exc:
        return {
            "status": "rebuildable_only",
            "collection": col,
            "reason": f"Qdrant 快照不可达（{type(exc).__name__}），恢复后可由 SQLite memories 重建向量索引",
        }


def _collect_dir_files(src_dir: Path, archive_prefix: str, *, exclude_dirs: tuple[str, ...] = ("__pycache__", ".git", ".pytest_cache")) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    if not src_dir.is_dir():
        return out
    base = src_dir.resolve()
    for p in sorted(base.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(base)
        if any(part in exclude_dirs for part in rel.parts):
            continue
        arc = f"{archive_prefix}/{rel.as_posix()}"
        out.append((arc, p))
    return out


@dataclass(frozen=True)
class ExportSummary:
    output_file: str
    bundle_size_bytes: int
    file_count: int
    sqlite_schema_version: int
    qdrant_status: str
    extensions_included: list[str]
    exported_at: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def export_bundle(
    *,
    repo_root: Path,
    data_dir: Path,
    output_file: Path,
    passphrase: str,
    include_qq_state: bool = False,
    qdrant_url: str = "",
    qdrant_collection: str = "botheart_memories",
) -> ExportSummary:
    """将中心全部持久化状态打包为认证加密的 .bhpack 迁移包。"""
    root = repo_root.resolve()
    dd = data_dir.resolve()
    db_path = dd / "botheart.db"
    if not db_path.is_file():
        raise FileNotFoundError(f"主数据库不存在：{db_path}")

    with tempfile.TemporaryDirectory(prefix="bh-export-") as tmp_str:
        stage = Path(tmp_str)
        # 1. SQLite 在线热备 + 完整性校验
        db_stage = stage / "databases"
        receipt = create_verified_backup(db_path, db_stage, filename="botheart.sqlite3")

        # 2. Qdrant 官方快照（若指定地址）
        qdrant_info = _try_qdrant_snapshot(qdrant_url, qdrant_collection, stage / "vectors")

        # 3. 归集所有受控文件（arcname -> actual Path）
        entries: list[tuple[str, Path]] = [
            ("databases/botheart.sqlite3", Path(receipt.backup_file)),
        ]
        if qdrant_info.get("status") == "captured":
            entries.append((qdrant_info["file"], stage / qdrant_info["file"]))

        if (dd / "nodes.json").is_file():
            entries.append(("state/nodes.json", dd / "nodes.json"))
        entries.extend(_collect_dir_files(dd / "napcat_config", "state/napcat_config"))
        entries.extend(_collect_dir_files(dd / "extensions", "extensions"))
        entries.extend(_collect_dir_files(dd / "secrets", "secrets/files"))
        if include_qq_state:
            entries.extend(_collect_dir_files(dd / "qq", "secrets/qq"))

        if (root / ".env").is_file():
            entries.append(("config/root.env", root / ".env"))
        if (root / "docker" / ".env").is_file():
            entries.append(("config/docker.env", root / "docker" / ".env"))

        # 4. 计算逐文件校验和与扩展清单
        checksums: dict[str, str] = {}
        file_records: list[dict[str, Any]] = []
        for arc, src in entries:
            digest = _sha256_file(src)
            checksums[arc] = digest
            file_records.append({"path": arc, "size_bytes": src.stat().st_size, "sha256": digest})

        ext_dir = dd / "extensions"
        ext_names = (
            sorted(p.name for p in ext_dir.iterdir() if p.is_dir() and not p.name.startswith((".", "__")))
            if ext_dir.is_dir()
            else []
        )

        now = int(time.time())
        manifest = {
            "format_version": _FORMAT_VERSION,
            "product": "BotHeart",
            "exported_at": now,
            "host_platform": platform.system(),
            "host_arch": platform.machine(),
            "sqlite_schema_version": receipt.schema_version,
            "sqlite_sha256": receipt.sha256,
            "sqlite_foreign_key_violations": receipt.foreign_key_violations,
            "qdrant": qdrant_info,
            "extensions": ext_names,
            "includes_qq_state": bool(include_qq_state),
            "excluded_by_policy": [
                {"id": "dind_dockerd_volume", "policy": "rebuild_on_target_host"},
                {"id": "desktop_device_token", "policy": "rebind_per_windows_machine"},
                {"id": "host_gateway_tls", "policy": "apply_parameterized_template_separately"},
            ],
            "files": file_records,
        }

        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        checksum_lines = "\n".join(f"{h}  {p}" for p, h in sorted(checksums.items())) + "\n"
        checksum_bytes = checksum_lines.encode("utf-8")

        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
            for meta_name, meta_bytes in (("manifest.json", manifest_bytes), ("checksums.sha256", checksum_bytes)):
                ti = tarfile.TarInfo(name=meta_name)
                ti.size = len(meta_bytes)
                ti.mtime = now
                ti.mode = 0o600
                tf.addfile(ti, io.BytesIO(meta_bytes))
            for arc, src in entries:
                tf.add(src, arcname=arc, recursive=False)

        encrypted = encrypt_bundle_bytes(tar_buf.getvalue(), passphrase)
        out = output_file.resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_out = tempfile.mkstemp(prefix=".bhpack-", suffix=".tmp", dir=str(out.parent))
        os.close(fd)
        tmp_out_path = Path(tmp_out)
        try:
            tmp_out_path.write_bytes(encrypted)
            os.replace(tmp_out_path, out)
        except BaseException:
            tmp_out_path.unlink(missing_ok=True)
            raise

        return ExportSummary(
            output_file=str(out),
            bundle_size_bytes=out.stat().st_size,
            file_count=len(entries),
            sqlite_schema_version=receipt.schema_version,
            qdrant_status=str(qdrant_info.get("status") or "skipped"),
            extensions_included=ext_names,
            exported_at=now,
        )


def _validate_tar_member_name(name: str) -> str:
    if not isinstance(name, str) or not name or ":" in name:
        raise ValueError(f"非法归档成员路径：{name!r}")
    if any(unicodedata.category(c).startswith("C") for c in name):
        raise ValueError(f"归档成员包含控制字符：{name!r}")
    clean = name.replace("\\", "/")
    if not clean or clean.startswith("/") or clean.startswith(".."):
        raise ValueError(f"非法归档成员路径：{name!r}")
    parts = [p for p in clean.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError(f"归档成员包含路径穿越段：{name!r}")
    for part in parts:
        stripped = part.rstrip(" .")
        if not stripped or stripped != part:
            raise ValueError(f"归档成员包含尾部空格或点号：{name!r}")
        stem = stripped.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            raise ValueError(f"归档成员包含系统保留设备名：{name!r}")
    return "/".join(parts)


def _unpack_and_verify_to_temp(bundle_path: Path, passphrase: str, dest_dir: Path) -> dict[str, Any]:
    """解密、校验全部安全约束与 SHA-256，并在隔离临时目录验证 SQLite 完整性。"""
    raw = bundle_path.resolve().read_bytes()
    tar_gz_bytes = decrypt_bundle_bytes(raw, passphrase)

    total_written = 0
    member_count = 0
    extracted: dict[str, Path] = {}
    seen_folded: set[str] = set()
    dest_resolved = dest_dir.resolve()
    with gzip.GzipFile(fileobj=io.BytesIO(tar_gz_bytes), mode="rb") as gz_raw:
        limited_gz = _LimitedReadStream(gz_raw, _MAX_EXTRACT_BYTES + 32 * 1024 * 1024)
        with tarfile.open(fileobj=limited_gz, mode="r|") as tf:
            for member in tf:
                member_count += 1
                if member_count > _MAX_EXTRACT_MEMBERS:
                    raise ValueError("迁移包归档条目数超出安全上限")
                if member.issym() or member.islnk() or member.isdev() or member.isfifo() or member.issparse():
                    raise ValueError(f"拒绝不安全的归档成员类型：{member.name!r}")
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError(f"拒绝非普通文件成员：{member.name!r}")
                rel = _validate_tar_member_name(member.name)
                folded = rel.casefold()
                if rel in extracted or folded in seen_folded:
                    raise ValueError(f"迁移包包含重复或大小写冲突归档成员：{rel!r}")
                seen_folded.add(folded)
                if member.size < 0 or total_written + int(member.size) > _MAX_EXTRACT_BYTES:
                    raise ValueError("迁移包解压总大小超出安全上限（2 GiB）")
                out_path = (dest_dir / rel).resolve()
                try:
                    out_path.relative_to(dest_resolved)
                except ValueError:
                    raise ValueError(f"检测到越界解包目标：{member.name!r}") from None
                out_path.parent.mkdir(parents=True, exist_ok=True)
                fobj = tf.extractfile(member)
                if fobj is None:
                    continue
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(str(out_path), flags, 0o600)
                with fobj, os.fdopen(fd, "wb") as wf:
                    while True:
                        chunk = fobj.read(65536)
                        if not chunk:
                            break
                        total_written += len(chunk)
                        if total_written > _MAX_EXTRACT_BYTES:
                            raise ValueError("迁移包解压总大小超出安全上限（2 GiB）")
                        wf.write(chunk)
                extracted[rel] = out_path

    if "manifest.json" not in extracted or "checksums.sha256" not in extracted:
        raise ValueError("迁移包缺少 manifest.json 或 checksums.sha256")
    manifest = json.loads(extracted["manifest.json"].read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("format_version") != _FORMAT_VERSION:
        raise ValueError(f"不支持的迁移包格式版本：{manifest.get('format_version')!r}")

    # 逐项核对 checksums.sha256，并禁止归档混入未列清单的额外文件
    listed_paths: set[str] = set()
    for line in extracted["checksums.sha256"].read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        expected_hash, rel_path = s.split("  ", 1)
        listed_paths.add(rel_path)
        target = extracted.get(rel_path)
        if target is None or not target.is_file():
            raise ValueError(f"迁移包缺少清单声明的文件：{rel_path}")
        actual_hash = _sha256_file(target)
        if actual_hash.lower() != expected_hash.lower():
            raise ValueError(f"文件校验和不一致：{rel_path}")
    extra_files = set(extracted.keys()) - listed_paths - {"manifest.json", "checksums.sha256"}
    if extra_files:
        raise ValueError(f"迁移包包含未登记校验和的多余文件：{sorted(extra_files)[:5]}")

    # 校验 SQLite 副本完整性（强制要求 manifest 声明 64 位 SHA-256）
    db_file = extracted.get("databases/botheart.sqlite3")
    if db_file is None:
        raise ValueError("迁移包缺少核心数据库 databases/botheart.sqlite3")
    expected_db_sha = str(manifest.get("sqlite_sha256") or "").strip()
    if len(expected_db_sha) != 64 or any(c not in "0123456789abcdefABCDEF" for c in expected_db_sha):
        raise ValueError("迁移包 manifest 缺少有效的 sqlite_sha256 校验和")
    verify_sqlite_backup(db_file, expected_sha256=expected_db_sha)
    return manifest


def check_bundle(bundle_path: Path, passphrase: str) -> dict[str, Any]:
    """只读预检迁移包（不写入目标生产目录）。"""
    with tempfile.TemporaryDirectory(prefix="bh-check-") as tmp_str:
        manifest = _unpack_and_verify_to_temp(bundle_path, passphrase, Path(tmp_str))
    return {
        "ok": True,
        "format_version": manifest["format_version"],
        "exported_at": manifest["exported_at"],
        "sqlite_schema_version": manifest["sqlite_schema_version"],
        "file_count": len(manifest.get("files") or []),
        "extensions": manifest.get("extensions") or [],
        "qdrant": manifest.get("qdrant") or {},
    }


def import_bundle(
    *,
    bundle_path: Path,
    target_root: Path,
    passphrase: str,
    force_overwrite: bool = False,
) -> dict[str, Any]:
    """四步隔离恢复到新实例目录（默认拒绝覆盖非空目录），恢复后自动执行 post-import 体检。"""
    target = target_root.resolve()
    if target.exists() and any(target.iterdir()) and not force_overwrite:
        raise FileExistsError(f"目标目录非空，已拒绝覆盖：{target}（如需覆盖请显式传 --force-overwrite）")

    with tempfile.TemporaryDirectory(prefix="bh-import-") as tmp_str:
        stage = Path(tmp_str)
        manifest = _unpack_and_verify_to_temp(bundle_path, passphrase, stage)

        def _is_reparse_or_link(p: Path) -> bool:
            return p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction())

        def _assert_safe_dest(path: Path) -> None:
            # 逐级检查目标及所有祖先目录（阻断 POSIX 符号链接与 Windows NTFS Junction 越界写）
            cur = path
            checked: list[Path] = []
            while True:
                checked.append(cur)
                if cur == target or cur.parent == cur:
                    break
                cur = cur.parent
            if target not in checked:
                raise ValueError(f"拒绝写入目标根目录之外：{path}")
            for anc in reversed(checked):
                if anc.exists() or _is_reparse_or_link(anc):
                    if _is_reparse_or_link(anc):
                        raise ValueError(f"拒绝穿过符号链接或目录联接写入：{anc}")

        data_dst = target / "data"
        _assert_safe_dest(data_dst)
        data_dst.mkdir(parents=True, exist_ok=True)
        if not data_dst.resolve().is_relative_to(target):
            raise ValueError(f"拒绝越界写入数据目录：{data_dst}")

        def _safe_copy_file(src: Path, dst: Path, *, mode: int | None = None) -> None:
            _assert_safe_dest(dst)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if _is_reparse_or_link(dst.parent) or not dst.parent.resolve().is_relative_to(target):
                raise ValueError(f"拒绝写入越界或符号链接目录：{dst.parent}")
            fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
            tmp_p = Path(tmp_name)
            fd_owned = True
            try:
                if mode is not None and os.name != "nt":
                    os.chmod(tmp_p, mode)
                fd_owned = False
                with src.open("rb") as rf, os.fdopen(fd, "wb") as wf:
                    shutil.copyfileobj(rf, wf)
                os.replace(tmp_p, dst)
            except BaseException:
                if fd_owned:
                    os.close(fd)
                tmp_p.unlink(missing_ok=True)
                raise

        def _safe_copy_tree(src_root: Path, dst_root: Path, *, private_mode: bool = False) -> None:
            _assert_safe_dest(dst_root)
            dst_root.mkdir(parents=True, exist_ok=True)
            if not dst_root.resolve().is_relative_to(target):
                raise ValueError(f"拒绝写入越界目录：{dst_root}")
            if private_mode and os.name != "nt":
                os.chmod(dst_root, 0o700)
            for item in src_root.rglob("*"):
                rel = item.relative_to(src_root)
                dst_item = dst_root / rel
                if item.is_dir():
                    _assert_safe_dest(dst_item)
                    dst_item.mkdir(parents=True, exist_ok=True)
                    if not dst_item.resolve().is_relative_to(target):
                        raise ValueError(f"拒绝写入越界子目录：{dst_item}")
                    if private_mode and os.name != "nt":
                        os.chmod(dst_item, 0o700)
                elif item.is_file():
                    _safe_copy_file(item, dst_item, mode=0o600 if private_mode else None)

        db_dst = data_dst / "botheart.db"
        # 覆盖恢复前必须清理旧 WAL/SHM/Journal，防止 SQLite 把旧帧重放到新恢复的库造成损坏（R9-05）
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = data_dst / f"botheart.db{suffix}"
            if sidecar.exists() or sidecar.is_symlink():
                sidecar.unlink(missing_ok=True)
        _safe_copy_file(stage / "databases" / "botheart.sqlite3", db_dst, mode=0o600)

        if (stage / "state" / "nodes.json").is_file():
            _safe_copy_file(stage / "state" / "nodes.json", data_dst / "nodes.json", mode=0o600)

        for src_rel, dst_rel, is_priv in (
            ("state/napcat_config", "data/napcat_config", True),
            ("extensions", "data/extensions", False),
            ("secrets/files", "data/secrets", True),
            ("secrets/qq", "data/qq", True),
            ("vectors", "data/qdrant_snapshots", False),
        ):
            src_sub = stage / src_rel
            if src_sub.is_dir():
                _safe_copy_tree(src_sub, target / dst_rel, private_mode=is_priv)

        if (stage / "config" / "root.env").is_file():
            _safe_copy_file(stage / "config" / "root.env", target / ".env", mode=0o600)
        if (stage / "config" / "docker.env").is_file():
            _safe_copy_file(stage / "config" / "docker.env", target / "docker" / ".env", mode=0o600)

    from botheart.ops.doctor import run_doctor

    post_report = run_doctor(repo_root=target, data_dir=target / "data", post_import=True)
    return {
        "ok": post_report.overall != "FAIL",
        "target_root": str(target),
        "sqlite_schema_version": manifest["sqlite_schema_version"],
        "extensions_restored": manifest.get("extensions") or [],
        "doctor_overall": post_report.overall,
        "doctor_counts": post_report.counts,
        "switchover_notice": (
            "单写切换提醒：启动新实例前请先停止旧实例，防止 QQ 消息重复消费、定时任务双跑或 Reverse WS 节点争抢连接。"
        ),
    }


def _read_passphrase(env_name: str | None) -> str:
    if env_name:
        val = os.environ.get(env_name, "")
        if not val:
            raise ValueError(f"环境变量 {env_name} 为空，无法读取迁移口令")
        return val
    return getpass.getpass("请输入迁移包加密口令（至少 8 字符）: ")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BotHeart 认证加密整机迁移工具（.bhpack）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_exp = sub.add_parser("export", help="导出认证加密整机迁移包")
    p_exp.add_argument("--root", type=Path, default=Path.cwd())
    p_exp.add_argument("--data-dir", type=Path, default=None)
    p_exp.add_argument("--output", type=Path, required=True)
    p_exp.add_argument("--passphrase-env", default="BOTHEART_MIGRATE_PASSPHRASE")
    p_exp.add_argument("--include-qq-state", action="store_true")
    p_exp.add_argument("--qdrant-url", default="")
    p_exp.add_argument("--qdrant-collection", default="botheart_memories")

    p_imp = sub.add_parser("import", help="预检或隔离恢复 .bhpack 迁移包")
    p_imp.add_argument("bundle", type=Path)
    p_imp.add_argument("--check", action="store_true", help="仅解密并校验完整性，不落盘")
    p_imp.add_argument("--target", type=Path, default=None, help="隔离恢复的新实例根目录")
    p_imp.add_argument("--passphrase-env", default="BOTHEART_MIGRATE_PASSPHRASE")
    p_imp.add_argument("--force-overwrite", action="store_true")

    args = parser.parse_args(argv)
    try:
        pw = _read_passphrase(args.passphrase_env)
        if args.cmd == "export":
            dd = args.data_dir or (args.root / "data")
            summary = export_bundle(
                repo_root=args.root,
                data_dir=dd,
                output_file=args.output,
                passphrase=pw,
                include_qq_state=args.include_qq_state,
                qdrant_url=args.qdrant_url,
                qdrant_collection=args.qdrant_collection,
            )
            print(json.dumps({"ok": True, **summary.to_dict()}, ensure_ascii=False, indent=2))
            return 0
        if args.check:
            res = check_bundle(args.bundle, pw)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.target is None:
            raise ValueError("恢复模式必须提供 --target <new-instance-dir>（或使用 --check 预检）")
        res = import_bundle(
            bundle_path=args.bundle,
            target_root=args.target,
            passphrase=pw,
            force_overwrite=args.force_overwrite,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
