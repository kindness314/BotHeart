import sqlite3

import pytest

from botheart.guardrails import GuardrailBlocked, GuardrailService


def test_history_read_failure_does_not_open_an_incident(tmp_path, monkeypatch):
    service = GuardrailService(tmp_path)

    def fail():
        raise sqlite3.OperationalError('history fixture')

    monkeypatch.setattr(service._store, 'history', fail)
    status = service.snapshot()
    assert not status['paused'] and status['incident'] is None
    assert status['storage_warning']
    service.check_open()


def test_storage_failure_can_be_recovered_through_existing_admin_confirmation(tmp_path, monkeypatch):
    service = GuardrailService(tmp_path)

    def fail(_):
        raise sqlite3.OperationalError('write fixture')

    with monkeypatch.context() as fault:
        fault.setattr(service._store, 'replace_prices', fail)
        with pytest.raises(GuardrailBlocked):
            service.set_prices([])
    incident = service.snapshot()['incident']
    with pytest.raises(ValueError):
        service.resume('different-incident', '核实存储', '管理员')
    with pytest.raises(GuardrailBlocked):
        service.check_open()
    service.resume(incident['id'], '核实存储', '管理员')
    service.check_open()
    assert not service.snapshot()['paused']


async def test_guardrail_notice_waits_for_owner_connection_and_deduplicates(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from botheart.config import settings
    from botheart.core.db import DB
    from botheart.main import AppContext
    from botheart.schemas.message import Platform

    monkeypatch.setattr(settings, 'owner_binding', 'qq:owner')
    db = DB(tmp_path / 'notice.db')
    await db.init()
    try:
        service = GuardrailService(tmp_path)
        service._storage_error(sqlite3.OperationalError('fixture'))
        adapter = SimpleNamespace(connected=False, send=AsyncMock())
        ctx = SimpleNamespace(db=db, guardrails=service, adapters={Platform.QQ: adapter})
        await AppContext._notify_guardrail_incident(ctx)
        adapter.send.assert_not_awaited()
        adapter.connected = True
        await AppContext._notify_guardrail_incident(ctx)
        await AppContext._notify_guardrail_incident(ctx)
        adapter.send.assert_awaited_once()
        channel, segments = adapter.send.await_args.args
        assert channel.key() == 'qq:private:owner' and '禁令存储' in segments[0].data['text']
    finally:
        await db.close()
