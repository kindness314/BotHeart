"""Companion 附件磁盘原件存储与缩略图纯工具层（供 Web 与 Agent 共同依赖，消除 agent -> web 反向依赖）。"""
from __future__ import annotations

import asyncio
import os
import re
from base64 import b64encode
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from botheart.config import settings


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


def unlink_attachment_blobs(db, attachment_ids: list[str]) -> None:
    for attachment_id in attachment_ids:
        try:
            attachment_blob_path(db, attachment_id).unlink(missing_ok=True)
        except (OSError, ValueError):
            pass


async def sweep_orphan_attachment_blobs(db) -> int:
    """回收数据库已被触发器/撤回/遗忘清理、但磁盘仍残留的 companion_attachments/*.bin 文件。"""
    blob_dir = attachment_blob_dir(db)
    if not blob_dir.is_dir():
        return 0
    disk_files = await asyncio.to_thread(
        lambda: [
            p
            for p in blob_dir.iterdir()
            if p.is_file() and p.suffix == ".bin" and re.fullmatch(r"[0-9a-f]{32}", p.stem)
        ]
    )
    if not disk_files:
        return 0
    rows = await db.query("SELECT id FROM companion_attachments")
    live_ids = {str(r["id"]) for r in rows}
    orphans = [p.stem for p in disk_files if p.stem not in live_ids]
    if orphans:
        await asyncio.to_thread(unlink_attachment_blobs, db, orphans)
    return len(orphans)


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
