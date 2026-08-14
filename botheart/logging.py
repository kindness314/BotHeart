"""日志配置：控制台 + 文件（data/logs/）。

- botheart.log：运行日志，按天轮转，保留 14 天。
- chat.log：聊天记录（收发消息、戳一戳），仅写文件，供人工翻阅。
"""
from __future__ import annotations

import logging
import sys
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

_FMT = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s")
_CHAT_FMT = logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
_LOG_KEEP_DAYS = 14


def _rotating_handler(path: Path, formatter: logging.Formatter) -> TimedRotatingFileHandler:
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = TimedRotatingFileHandler(
        path, when="midnight", backupCount=_LOG_KEEP_DAYS, encoding="utf-8"
    )
    fh.setFormatter(formatter)
    return fh


def setup_logging(data_dir: Path, level: int = logging.INFO) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "logs").mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(level)
    # 防止重复添加 handler（热重载/测试多次调用）
    if any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        return

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(_FMT)
    root.addHandler(sh)
    root.addHandler(_rotating_handler(data_dir / "logs" / "botheart.log", _FMT))


def setup_chat_log(data_dir: Path) -> logging.Logger:
    """聊天记录日志（data/logs/chat.log）：记录所有收发消息，只写文件。"""
    logger = logging.getLogger("botheart.chat")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        logger.addHandler(_rotating_handler(data_dir / "logs" / "chat.log", _CHAT_FMT))
    return logger


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
