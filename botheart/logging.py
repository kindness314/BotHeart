"""日志配置：控制台 + 文件（data/logs/botheart.log）。"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

_FMT = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s")


def setup_logging(data_dir: Path, level: int = logging.INFO) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(level)
    # 防止重复添加 handler
    if any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        return

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(_FMT)
    root.addHandler(sh)

    fh = logging.FileHandler(log_dir / "botheart.log", encoding="utf-8")
    fh.setFormatter(_FMT)
    root.addHandler(fh)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
