"""Companion 附件磁盘原件存储与缩略图纯工具层（供 Web 与 Agent 共同依赖，消除 agent -> web 反向依赖）。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import logging
import os
import re
import time
from base64 import b64encode
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from botheart.config import settings

log = logging.getLogger(__name__)

# 正在写入并等待数据库登记的伴侣附件 ID 集合，防止运行期孤儿扫描误删刚落盘的原件
_IN_FLIGHT_BLOBS: set[str] = set()


@contextmanager
def blob_write_guard(attachment_id: str):
    _IN_FLIGHT_BLOBS.add(attachment_id)
    try:
        yield
    finally:
        _IN_FLIGHT_BLOBS.discard(attachment_id)


def attachment_blob_dir(db) -> Path:
    db_path = getattr(db, "path", "") or ""
    if db_path and str(db_path) != ":memory:":
        return Path(db_path).parent / "companion_attachments"
    return Path(settings.data_dir) / "companion_attachments"


def attachment_blob_path(db, attachment_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", attachment_id):
        raise ValueError("Invalid attachment id")
    return attachment_blob_dir(db) / f"{attachment_id}.bin"


def write_attachment_blob(db, attachment_id: str, data: bytes) -> None:
    target = attachment_blob_path(db, attachment_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_bytes(data)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, target)


def read_attachment_blob(db, attachment_id: str, db_body: bytes | None) -> bytes | None:
    if db_body:
        return bytes(db_body)
    target = attachment_blob_path(db, attachment_id)
    if not target.is_file():
        return None
    try:
        return target.read_bytes()
    except OSError:
        return None


def unlink_attachment_blobs(db, attachment_ids: list[str]) -> int:
    deleted = 0
    for attachment_id in attachment_ids:
        try:
            path = attachment_blob_path(db, attachment_id)
            if path.exists():
                path.unlink()
                deleted += 1
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            log.warning("删除伴侣附件磁盘文件失败 (%s): %s", attachment_id, exc)
    return deleted


async def sweep_orphan_attachment_blobs(db, *, min_age_seconds: float = 60.0) -> int:
    """回收数据库已被触发器/撤回/遗忘清理、但磁盘仍残留的 companion_attachments/*.bin 文件。

    运行期默认跳过正在上传（_IN_FLIGHT_BLOBS）或 mtime 距今不足 min_age_seconds 的新文件，
    并在删除前二次核对数据库引用，防止与并发上传竞态误删刚写入的原件。
    """
    blob_dir = attachment_blob_dir(db)
    if not blob_dir.is_dir():
        return 0
    now = time.time()
    in_flight_snapshot = frozenset(_IN_FLIGHT_BLOBS)

    def _scan_candidates() -> list[str]:
        candidates: list[str] = []
        for p in blob_dir.iterdir():
            if not (p.is_file() and p.suffix == ".bin" and re.fullmatch(r"[0-9a-f]{32}", p.stem)):
                continue
            if p.stem in in_flight_snapshot:
                continue
            if min_age_seconds > 0:
                try:
                    if (now - p.stat().st_mtime) < min_age_seconds:
                        continue
                except OSError:
                    continue
            candidates.append(p.stem)
        return candidates

    candidate_ids = await asyncio.to_thread(_scan_candidates)
    if not candidate_ids:
        return 0
    rows = await db.query("SELECT id FROM companion_attachments")
    live_ids = {str(r["id"]) for r in rows}
    orphans = [aid for aid in candidate_ids if aid not in live_ids and aid not in _IN_FLIGHT_BLOBS]
    if not orphans:
        return 0
    # 删除前二次核对，避免查询后、删除前并发插入的记录被误删
    ph = ",".join("?" for _ in orphans)
    recheck = await db.query(f"SELECT id FROM companion_attachments WHERE id IN ({ph})", tuple(orphans))
    recheck_live = {str(r["id"]) for r in recheck}
    confirmed = [aid for aid in orphans if aid not in recheck_live and aid not in _IN_FLIGHT_BLOBS]
    if not confirmed:
        return 0
    return await asyncio.to_thread(unlink_attachment_blobs, db, confirmed)


def make_thumbnail(data: bytes) -> str:
    try:
        with Image.open(BytesIO(data), formats=["PNG", "JPEG", "WEBP", "GIF", "BMP"]) as source:
            if source.width * source.height > 20_000_000:
                return ""
            source.thumbnail((128, 128))
            output = BytesIO()
            ImageOps.exif_transpose(source).convert("RGB").save(output, format="JPEG", quality=72)
        return b64encode(output.getvalue()).decode("ascii")
    except (OSError, ValueError, Image.DecompressionBombError):
        return ""
