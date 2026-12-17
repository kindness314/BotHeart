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
import struct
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
_MAGIC_V2 = b"BHPK\x02"
_SALT_LEN = 16
_NONCE_LEN = 12
_NONCE_PREFIX_LEN = 8
_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB 流式分块加密，避免大迁移包整包驻留内存
_PBKDF2_ITERS = 600_000
_FORMAT_VERSION = 1
_MAX_EXTRACT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB 解压上限防炸弹
_MAX_CIPHERTEXT_BYTES = _MAX_EXTRACT_BYTES + 64 * 1024 * 1024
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


def encrypt_stream_to_file(src_path: Path, dst_path: Path, passphrase: str) -> None:
    """v2 有序认证分块流式加密（BHPK\\x02）：4 MiB 分块 AES-256-GCM，AAD 绑定块序与终结标记。"""
    salt = secrets.token_bytes(_SALT_LEN)
    nonce_prefix = secrets.token_bytes(_NONCE_PREFIX_LEN)
    header = _MAGIC_V2 + salt + nonce_prefix
    aesgcm = AESGCM(_derive_key(passphrase, salt))
    with src_path.open("rb") as rf, dst_path.open("wb") as wf:
        wf.write(header)
        chunk_idx = 0
        current = rf.read(_CHUNK_SIZE)
        while True:
            nxt = rf.read(_CHUNK_SIZE) if current else b""
            is_final = 1 if not nxt else 0
            nonce = nonce_prefix + struct.pack(">I", chunk_idx)
            aad = header + struct.pack(">IB", chunk_idx, is_final)
            ct = aesgcm.encrypt(nonce, current, aad)
            wf.write(struct.pack(">IB", len(ct), is_final))
            wf.write(ct)
            if is_final:
                break
            current = nxt
            chunk_idx += 1


def decrypt_file_to_stream(src_path: Path, dst_path: Path, passphrase: str) -> None:
    """流式解密 .bhpack（兼容 v1 整包 BHPK\\x01 与 v2 分块流式 BHPK\\x02）。

    先在已打开描述符上校验密文上限，明文写入 0o600 临时文件，全流认证通过后再原子替换，
    杜绝中途认证失败在磁盘残留半截明文（P1-5）。
    """
    resolved = src_path.resolve()
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.parent / f".bh-dec-tmp-{secrets.token_hex(6)}"
    with resolved.open("rb") as rf:
        fsize = os.fstat(rf.fileno()).st_size
        if fsize > _MAX_CIPHERTEXT_BYTES:
            raise ValueError("迁移包密文大小超出安全上限")
        magic = rf.read(len(_MAGIC))
        try:
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                wf = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            with wf:
                if magic == _MAGIC:
                    rf.seek(0)
                    plaintext = decrypt_bundle_bytes(rf.read(_MAX_CIPHERTEXT_BYTES + 1), passphrase)
                    wf.write(plaintext)
                elif magic == _MAGIC_V2:
                    salt = rf.read(_SALT_LEN)
                    nonce_prefix = rf.read(_NONCE_PREFIX_LEN)
                    if len(salt) != _SALT_LEN or len(nonce_prefix) != _NONCE_PREFIX_LEN:
                        raise ValueError("无效的 .bhpack 迁移包格式（魔数或长度不合法）")
                    header = _MAGIC_V2 + salt + nonce_prefix
                    aesgcm = AESGCM(_derive_key(passphrase, salt))
                    chunk_idx = 0
                    total_plain = 0
                    max_plain = _MAX_EXTRACT_BYTES + 32 * 1024 * 1024
                    saw_final = False
                    while True:
                        meta = rf.read(5)
                        if not meta:
                            break
                        if len(meta) != 5:
                            raise ValueError("迁移包解密或认证校验失败（口令错误或文件已被篡改）")
                        ct_len, is_final = struct.unpack(">IB", meta)
                        if is_final not in (0, 1) or ct_len < 16 or ct_len > _CHUNK_SIZE + 16:
                            raise ValueError("迁移包解密或认证校验失败（口令错误或文件已被篡改）")
                        ct = rf.read(ct_len)
                        if len(ct) != ct_len:
                            raise ValueError("迁移包解密或认证校验失败（口令错误或文件已被篡改）")
                        nonce = nonce_prefix + struct.pack(">I", chunk_idx)
                        aad = header + struct.pack(">IB", chunk_idx, is_final)
                        try:
                            plain = aesgcm.decrypt(nonce, ct, aad)
                        except InvalidTag as exc:
                            raise ValueError("迁移包解密或认证校验失败（口令错误或文件已被篡改）") from exc
                        total_plain += len(plain)
                        if total_plain > max_plain:
                            raise ValueError("迁移包解压流超出安全上限")
                        wf.write(plain)
                        chunk_idx += 1
                        if is_final == 1:
                            saw_final = True
                            if rf.read(1):
                                raise ValueError("迁移包解密或认证校验失败（存在多余尾部字节）")
                            break
                    if not saw_final:
                        raise ValueError("迁移包解密或认证校验失败（流被截断）")
                else:
                    raise ValueError("无效的 .bhpack 迁移包格式（魔数或长度不合法）")
            os.replace(tmp_path, dst_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise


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
    include_weixin_state: bool = False,
    include_admin_token: bool = True,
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
        # 1. SQLite 在线热备 + 完整性校验（主库 + Guardrails 护栏库 + 独立阅读语料库）
        db_stage = stage / "databases"
        receipt = create_verified_backup(db_path, db_stage, filename="botheart.sqlite3")
        guardrails_receipt = None
        guardrails_path = dd / "guardrails.sqlite3"
        if guardrails_path.is_file():
            guardrails_receipt = create_verified_backup(
                guardrails_path, db_stage, filename="guardrails.sqlite3"
            )
        corpus_receipt = None
        corpus_path = dd / "reading_corpus.sqlite3"
        if corpus_path.is_file():
            corpus_receipt = create_verified_backup(
                corpus_path, db_stage, filename="reading_corpus.sqlite3"
            )

        # 2. Qdrant 官方快照（若指定地址）
        qdrant_info = _try_qdrant_snapshot(qdrant_url, qdrant_collection, stage / "vectors")

        # 3. 归集所有受控文件（arcname -> actual Path），非 DB 活文件先快照到临时区消除哈希/归档 TOCTOU
        raw_entries: list[tuple[str, Path, bool]] = [
            ("databases/botheart.sqlite3", Path(receipt.backup_file), True),
        ]
        if guardrails_receipt is not None:
            raw_entries.append(("databases/guardrails.sqlite3", Path(guardrails_receipt.backup_file), True))
        if corpus_receipt is not None:
            raw_entries.append(("databases/reading_corpus.sqlite3", Path(corpus_receipt.backup_file), True))
        if qdrant_info.get("status") == "captured":
            raw_entries.append((qdrant_info["file"], stage / qdrant_info["file"], True))

        if (dd / "nodes.json").is_file() and not (dd / "nodes.json").is_symlink():
            raw_entries.append(("state/nodes.json", dd / "nodes.json", False))
        if (dd / "persona.yaml").is_file() and not (dd / "persona.yaml").is_symlink():
            raw_entries.append(("state/persona.yaml", dd / "persona.yaml", False))
        for arc, p in _collect_dir_files(dd / "companion_attachments", "state/companion_attachments"):
            raw_entries.append((arc, p, False))
        for arc, p in _collect_dir_files(dd / "reading", "state/reading"):
            raw_entries.append((arc, p, False))
        for arc, p in _collect_dir_files(dd / "reading-full-round1", "state/reading-full-round1"):
            raw_entries.append((arc, p, False))
        for arc, p in _collect_dir_files(dd / "napcat_config", "state/napcat_config"):
            raw_entries.append((arc, p, False))
        for arc, p in _collect_dir_files(dd / "extensions", "extensions"):
            raw_entries.append((arc, p, False))
        for arc, p in _collect_dir_files(dd / "plugins", "plugins"):
            raw_entries.append((arc, p, False))
        for arc, p in _collect_dir_files(dd / "secrets", "secrets/files"):
            raw_entries.append((arc, p, False))
        if include_admin_token and (dd / "admin_token.txt").is_file() and not (dd / "admin_token.txt").is_symlink():
            raw_entries.append(("secrets/admin_token.txt", dd / "admin_token.txt", False))
        if include_qq_state:
            for arc, p in _collect_dir_files(dd / "qq", "secrets/qq"):
                raw_entries.append((arc, p, False))
        if include_weixin_state:
            for arc, p in _collect_dir_files(dd / "weixin", "secrets/weixin"):
                raw_entries.append((arc, p, False))

        if (root / ".env").is_file() and not (root / ".env").is_symlink():
            raw_entries.append(("config/root.env", root / ".env", False))
        if (root / "docker" / ".env").is_file() and not (root / "docker" / ".env").is_symlink():
            raw_entries.append(("config/docker.env", root / "docker" / ".env", False))

        # 导出前预检导入条目数与总大小预算，避免生成无法通过自身导入校验的包
        if len(raw_entries) + 2 > _MAX_EXTRACT_MEMBERS:
            raise ValueError(
                f"迁移包文件数量（{len(raw_entries) + 2}）超过导入上限（{_MAX_EXTRACT_MEMBERS}），请先清理旧文件或分批归档"
            )

        snap_root = stage / "_snapshot"
        entries: list[tuple[str, Path]] = []
        seen_folded: set[str] = set()
        total_payload_bytes = 0
        for arc, src, already_staged in raw_entries:
            norm_arc = _validate_tar_member_name(arc)
            folded = norm_arc.casefold()
            if folded in seen_folded:
                raise ValueError(f"迁移包导出检测到大小写折叠重名冲突：{norm_arc!r}（无法安全跨平台恢复）")
            seen_folded.add(folded)
            if already_staged:
                staged_path = src
            else:
                staged_path = snap_root / arc
                staged_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, staged_path)
            fsize = staged_path.stat().st_size
            total_payload_bytes += fsize
            if total_payload_bytes > _MAX_EXTRACT_BYTES:
                raise ValueError(
                    f"迁移包未压缩总大小超过导入上限（{_MAX_EXTRACT_BYTES // (1024 * 1024)} MiB），已中止导出"
                )
            entries.append((arc, staged_path))

        # 4. 计算逐文件校验和与扩展清单（基于稳定快照，杜绝热写 TOCTOU）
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
            "guardrails_sha256": guardrails_receipt.sha256 if guardrails_receipt is not None else "",
            "reading_corpus_sha256": corpus_receipt.sha256 if corpus_receipt is not None else "",
            "qdrant": qdrant_info,
            "extensions": ext_names,
            "includes_qq_state": bool(include_qq_state),
            "includes_admin_token": any(arc == "secrets/admin_token.txt" for arc, _ in entries),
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
        if total_payload_bytes + len(manifest_bytes) + len(checksum_bytes) > _MAX_EXTRACT_BYTES:
            raise ValueError("迁移包总大小（含清单）超过导入上限（2 GiB），已中止导出")

        tar_stage = stage / "bundle.tar.gz"
        with tarfile.open(tar_stage, mode="w:gz") as tf:
            for meta_name, meta_bytes in (("manifest.json", manifest_bytes), ("checksums.sha256", checksum_bytes)):
                ti = tarfile.TarInfo(name=meta_name)
                ti.size = len(meta_bytes)
                ti.mtime = now
                ti.mode = 0o600
                tf.addfile(ti, io.BytesIO(meta_bytes))
            for arc, src in entries:
                tf.add(src, arcname=arc, recursive=False)

        out = output_file.resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_out = tempfile.mkstemp(prefix=".bhpack-", suffix=".tmp", dir=str(out.parent))
        os.close(fd)
        tmp_out_path = Path(tmp_out)
        try:
            encrypt_stream_to_file(tar_stage, tmp_out_path, passphrase)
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
    """流式解密、校验全部安全约束与 SHA-256，并在隔离临时目录验证 SQLite 完整性。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dec_tar = dest_dir / f".bh-dec-{secrets.token_hex(4)}.tar.gz"
    total_written = 0
    member_count = 0
    extracted: dict[str, Path] = {}
    seen_folded: set[str] = set()
    dest_resolved = dest_dir.resolve()
    try:
        decrypt_file_to_stream(bundle_path, dec_tar, passphrase)
        with gzip.GzipFile(filename=dec_tar, mode="rb") as gz_raw:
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
    finally:
        dec_tar.unlink(missing_ok=True)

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

    for sec_arc, sha_field in (
        ("databases/guardrails.sqlite3", "guardrails_sha256"),
        ("databases/reading_corpus.sqlite3", "reading_corpus_sha256"),
    ):
        sec_file = extracted.get(sec_arc)
        if sec_file is not None:
            expected_sec = str(manifest.get(sha_field) or "").strip()
            if len(expected_sec) != 64 or any(c not in "0123456789abcdefABCDEF" for c in expected_sec):
                raise ValueError(f"迁移包 manifest 缺少有效的 {sha_field} 校验和")
            verify_sqlite_backup(sec_file, expected_sha256=expected_sec)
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

        target.mkdir(parents=True, exist_ok=True)
        data_dst = target / "data"
        _assert_safe_dest(data_dst)
        if data_dst.exists() and not data_dst.resolve().is_relative_to(target):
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

        # 在 target 同分区先完整组装 data 暂存树，验证无误后整目录原子切换，避免 --force-overwrite 中途损毁原实例
        tx_token = secrets.token_hex(6)
        staged_data = target / f".bh-import-data-{tx_token}"
        prev_data = target / f".bh-import-prev-{tx_token}"
        _assert_safe_dest(staged_data)
        staged_data.mkdir(parents=True, exist_ok=False)

        env_backups: list[tuple[Path, bytes | None]] = []
        swapped_data = False
        try:
            _safe_copy_file(stage / "databases" / "botheart.sqlite3", staged_data / "botheart.db", mode=0o600)
            if (stage / "databases" / "guardrails.sqlite3").is_file():
                _safe_copy_file(
                    stage / "databases" / "guardrails.sqlite3",
                    staged_data / "guardrails.sqlite3",
                    mode=0o600,
                )
            if (stage / "databases" / "reading_corpus.sqlite3").is_file():
                _safe_copy_file(
                    stage / "databases" / "reading_corpus.sqlite3",
                    staged_data / "reading_corpus.sqlite3",
                    mode=0o600,
                )
            if (stage / "state" / "nodes.json").is_file():
                _safe_copy_file(stage / "state" / "nodes.json", staged_data / "nodes.json", mode=0o600)
            if (stage / "state" / "persona.yaml").is_file():
                _safe_copy_file(stage / "state" / "persona.yaml", staged_data / "persona.yaml", mode=0o600)
            if (stage / "secrets" / "admin_token.txt").is_file():
                _safe_copy_file(
                    stage / "secrets" / "admin_token.txt",
                    staged_data / "admin_token.txt",
                    mode=0o600,
                )

            for src_rel, dst_sub, is_priv in (
                ("state/companion_attachments", "companion_attachments", True),
                ("state/reading", "reading", False),
                ("state/reading-full-round1", "reading-full-round1", False),
                ("state/napcat_config", "napcat_config", True),
                ("extensions", "extensions", False),
                ("plugins", "plugins", True),
                ("secrets/files", "secrets", True),
                ("secrets/qq", "qq", True),
                ("secrets/weixin", "weixin", True),
                ("vectors", "qdrant_snapshots", False),
            ):
                src_sub = stage / src_rel
                if src_sub.is_dir():
                    _safe_copy_tree(src_sub, staged_data / dst_sub, private_mode=is_priv)

            # 校验目标 .env / docker/.env 路径安全并记录原内容以便失败回滚
            env_ops: list[tuple[Path, Path]] = []
            if (stage / "config" / "root.env").is_file():
                dst_env = target / ".env"
                _assert_safe_dest(dst_env)
                env_ops.append((stage / "config" / "root.env", dst_env))
            if (stage / "config" / "docker.env").is_file():
                dst_denv = target / "docker" / ".env"
                _assert_safe_dest(dst_denv)
                env_ops.append((stage / "config" / "docker.env", dst_denv))

            for _, dst_env in env_ops:
                env_backups.append((dst_env, dst_env.read_bytes() if dst_env.is_file() else None))

            # 整目录切换 data（旧目录移入 prev_data 以便任何后续失败都能完整回滚）
            if data_dst.exists():
                os.rename(data_dst, prev_data)
            os.rename(staged_data, data_dst)
            swapped_data = True

            for src_env, dst_env in env_ops:
                _safe_copy_file(src_env, dst_env, mode=0o600)

            from botheart.ops.doctor import run_doctor

            # 在删除旧实例备份 prev_data 之前先执行恢复后体检；若 FAIL 则触发事务回滚保留旧环境（P1-5）
            post_report = run_doctor(repo_root=target, data_dir=target / "data", post_import=True)
            if post_report.overall == "FAIL":
                raise RuntimeError("post_import_doctor_failed")
        except BaseException as exc:
            # 事务性回滚：恢复原 data 与原 .env 文件
            rollback_errors: list[str] = []
            for dst_env, old_bytes in reversed(env_backups):
                try:
                    if old_bytes is None:
                        dst_env.unlink(missing_ok=True)
                    else:
                        _assert_safe_dest(dst_env)
                        if dst_env.is_file() and dst_env.read_bytes() == old_bytes:
                            continue
                        dst_env.parent.mkdir(parents=True, exist_ok=True)
                        tmp_env = dst_env.parent / f".bh-env-rb-{secrets.token_hex(4)}"
                        fd = os.open(str(tmp_env), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        try:
                            with os.fdopen(fd, "wb") as fh:
                                fh.write(old_bytes)
                            os.replace(tmp_env, dst_env)
                        except BaseException:
                            tmp_env.unlink(missing_ok=True)
                            raise
                except OSError as rb_exc:
                    rollback_errors.append(f"{dst_env}: {rb_exc}")
            if swapped_data:
                try:
                    if data_dst.exists():
                        shutil.rmtree(data_dst)
                    if prev_data.exists():
                        os.rename(prev_data, data_dst)
                except OSError as rb_exc:
                    rollback_errors.append(f"原数据目录仍保存在 {prev_data}，回滚失败: {rb_exc}")
            elif prev_data.exists() and not data_dst.exists():
                try:
                    os.rename(prev_data, data_dst)
                except OSError as rb_exc:
                    rollback_errors.append(f"原数据目录仍保存在 {prev_data}，回滚失败: {rb_exc}")
            shutil.rmtree(staged_data, ignore_errors=True)
            if rollback_errors:
                raise RuntimeError(
                    f"迁移导入失败且回滚不完整（{'; '.join(rollback_errors)}）"
                ) from exc
            if isinstance(exc, RuntimeError) and str(exc) == "post_import_doctor_failed":
                return {
                    "ok": False,
                    "rolled_back": True,
                    "target_root": str(target),
                    "sqlite_schema_version": manifest["sqlite_schema_version"],
                    "extensions_restored": [],
                    "doctor_overall": post_report.overall,
                    "doctor_counts": post_report.counts,
                    "switchover_notice": "恢复后体检 FAIL，已自动回滚至原实例目录。",
                }
            raise
        else:
            if prev_data.exists():
                shutil.rmtree(prev_data, ignore_errors=True)

    return {
        "ok": True,
        "rolled_back": False,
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
    p_exp.add_argument("--include-weixin-state", action="store_true")
    p_exp.add_argument(
        "--exclude-admin-token",
        action="store_true",
        help="不导出 data/admin_token.txt，要求目标实例重新签发本地管理员令牌",
    )
    p_exp.add_argument("--qdrant-url", default="")
    p_exp.add_argument("--qdrant-collection", default="botheart_memories")

    p_imp = sub.add_parser("import", help="预检或隔离恢复 .bhpack 迁移包")
    p_imp.add_argument("bundle", type=Path)
    p_imp.add_argument("--check", action="store_true", help="仅在私有临时目录解密校验，不写入目标生产目录")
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
                include_weixin_state=args.include_weixin_state,
                include_admin_token=not args.exclude_admin_token,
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
