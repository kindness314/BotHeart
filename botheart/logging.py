"""日志配置：控制台 + 文件（data/logs/）。

- botheart.log：运行日志，按天轮转，保留 14 天。
- chat.log：聊天记录（收发消息、戳一戳），仅写文件，供人工翻阅。
"""
from __future__ import annotations

import gzip
import logging
import shutil
import sys
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from datetime import date, timedelta
from tempfile import NamedTemporaryFile

class _RedactingFormatter(logging.Formatter):
    """格式化完整日志输出（含 exc_info / stack_info）后统一脱敏密钥字面量，防止异常堆栈泄密。"""

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        try:
            from botheart.memory.experience import redact_secrets

            return redact_secrets(rendered)
        except Exception:
            return rendered


_FMT = _RedactingFormatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s")
_CHAT_FMT = _RedactingFormatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
_LOG_KEEP_DAYS = 14


class _SecretRedactFilter(logging.Filter):
    """在运行日志落盘与控制台输出前统一脱敏凭据字面量。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            from botheart.memory.experience import redact_secrets

            rendered = record.getMessage()
            redacted = redact_secrets(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = None
        except Exception:
            pass
        return True


def _rotating_handler(path: Path, formatter: logging.Formatter) -> TimedRotatingFileHandler:
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = TimedRotatingFileHandler(
        path, when="midnight", backupCount=_LOG_KEEP_DAYS, encoding="utf-8"
    )
    fh.setFormatter(formatter)
    fh.addFilter(_SecretRedactFilter())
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
    sh.addFilter(_SecretRedactFilter())
    root.addHandler(sh)
    root.addHandler(_rotating_handler(data_dir / "logs" / "botheart.log", _FMT))


class _ChatLogHandler(TimedRotatingFileHandler):
    def __init__(self, path: Path, retention_days: int) -> None:
        super().__init__(path, when="midnight", backupCount=retention_days, encoding="utf-8", delay=True)
        self.namer = lambda name: name + ".gz"
        self.setFormatter(_CHAT_FMT)

    def rotate(self, source: str, dest: str) -> None:
        path = Path(source)
        if not path.exists():
            return
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            staged = Path(temp.name)
        try:
            with path.open("rb") as incoming, gzip.open(staged, "wb") as outgoing:
                shutil.copyfileobj(incoming, outgoing)
            staged.replace(dest)
            path.unlink()
        finally:
            staged.unlink(missing_ok=True)

    def getFilesToDelete(self) -> list[str]:
        path = Path(self.baseFilename)
        cutoff = date.today() - timedelta(days=self.backupCount)
        expired = []
        for entry in path.parent.glob(path.name + ".*"):
            suffix = entry.name[len(path.name) + 1:].removesuffix(".gz")
            try:
                day = date.fromisoformat(suffix)
            except ValueError:
                continue
            if suffix == day.isoformat() and day < cutoff:
                expired.append(str(entry))
        return expired


class _RedactChatBody(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        from botheart.memory.experience import redact_secrets

        record.msg = redact_secrets(record.getMessage())
        record.args = ()
        return True


def setup_chat_log(data_dir: Path, retention_days: int = _LOG_KEEP_DAYS) -> logging.Logger:
    """聊天记录日志（data/logs/chat.log）：记录所有收发消息，只写文件。"""
    logger = logging.getLogger("botheart.chat")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        path = data_dir / "logs" / "chat.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = _ChatLogHandler(path, retention_days)
        handler.addFilter(_RedactChatBody())
        logger.addHandler(handler)
    return logger


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
