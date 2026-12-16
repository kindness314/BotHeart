"""读取以作品 ID 标注的既有分段归档，保留来源不确定性。"""
from __future__ import annotations

import json
import re
from pathlib import Path

from botheart.agent.reading.sources import check_work_id

_DIRECTORY = re.compile(r"books(?:[0-9]+)?\Z")
_MAX_ARCHIVE_BYTES = 8 * 1024 * 1024


def archive_work_ids(root: Path) -> set[str]:
    if not root.is_dir():
        return set()
    ids: set[str] = set()
    for folder in root.iterdir():
        if folder.is_symlink() or not folder.is_dir() or not _DIRECTORY.fullmatch(folder.name):
            continue
        for file in folder.glob("*.json"):
            if not file.is_symlink() and file.is_file() and not file.stem.startswith("_"):
                ids.add(file.stem)
    return ids


def read_archive_passage(root: Path, work_id: str, offset: int) -> dict:
    check_work_id(work_id)
    if not root.is_dir():
        raise ValueError("没有已配置的阅读归档")
    folders = sorted(p for p in root.iterdir() if not p.is_symlink() and p.is_dir() and _DIRECTORY.fullmatch(p.name))
    for folder in folders:
        path = folder / f"{work_id}.json"
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as handle:
            raw = handle.read(_MAX_ARCHIVE_BYTES + 1)
        if len(raw) > _MAX_ARCHIVE_BYTES:
            raise ValueError("阅读归档文件超过大小上限")
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("work") != work_id or not isinstance(data.get("blocks"), list):
            raise ValueError("阅读归档的作品标识或内容不合规")
        blocks = data["blocks"]
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 or offset >= len(blocks):
            raise ValueError(f"归档段落序号超出范围，共 {len(blocks)} 段")
        if not isinstance(blocks[offset], str) or not blocks[offset].strip():
            raise ValueError("归档段落为空或格式不合规")
        source = {"archive": f"{folder.name}/{path.name}", "ebook": data.get("ebook")}
        return {"kind": "archived_passage", "text": blocks[offset], "source": source,
                "offset": offset, "total_passages": len(blocks),
                "description": "既有归档中的文本片段；作品归属按归档标注，来源尚未重新核验，不代表读完全书。"}
    raise ValueError("该作品没有已保存的分段归档")
