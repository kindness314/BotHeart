import gzip
import logging

import pytest
from pydantic import ValidationError

from botheart.config import Settings
from botheart.logging import setup_chat_log


def test_chat_log_rotates_to_gzip_and_keeps_redacted_body(tmp_path, monkeypatch):
    logger = logging.getLogger('botheart.chat')
    monkeypatch.setattr(logger, 'handlers', [])
    setup_chat_log(tmp_path)
    handler = logger.handlers[0]
    synthetic = 'sk-' + 'A1b2C3d4' * 5
    try:
        logger.info('合成对话正文 %s', synthetic)
        handler.doRollover()
        archived, = (tmp_path / 'logs').glob('chat.log.*.gz')
        with gzip.open(archived, 'rt', encoding='utf-8') as stream:
            text = stream.read()
        assert '合成对话正文' in text
        assert synthetic not in text
        logger.info('当天正文')
        assert '当天正文' in (tmp_path / 'logs' / 'chat.log').read_text(encoding='utf-8')
    finally:
        handler.close()


def test_chat_log_retention_rejects_less_than_one_week():
    with pytest.raises(ValidationError, match='chat_log_retention_days'):
        Settings(chat_log_retention_days=6, _env_file=None)
