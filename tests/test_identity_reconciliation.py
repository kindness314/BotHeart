import asyncio

from botheart.config import settings
from botheart.core.db import DB
from botheart.identity import IdentityResolver
from botheart.schemas.message import Platform


async def test_owner_reconciliation_revokes_removed_binding(tmp_path, monkeypatch):
    db = DB(tmp_path / 'identity.db')
    await db.init()
    resolver = IdentityResolver(db)
    try:
        monkeypatch.setattr(settings, 'owner_binding', 'qq:old')
        await resolver.init()
        assert await resolver.is_owner(Platform.QQ, 'old')
        monkeypatch.setattr(settings, 'owner_binding', 'qq:new')
        await resolver.init()
        assert not await resolver.is_owner(Platform.QQ, 'old')
        assert await resolver.is_owner(Platform.QQ, 'new')
    finally:
        await db.close()


async def test_simultaneous_first_messages_create_one_person(tmp_path):
    db = DB(tmp_path / 'identity.db')
    await db.init()
    resolver = IdentityResolver(db)
    try:
        first, second = await asyncio.gather(
            resolver.resolve(Platform.QQ, 'person'), resolver.resolve(Platform.QQ, 'person'),
        )
        assert first.id == second.id
        assert (await db.query_one('SELECT COUNT(*) AS n FROM persons'))['n'] == 1
    finally:
        await db.close()


async def test_existing_identity_activity_writes_at_most_once_per_minute(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from botheart.identity import resolver as module

    clock = SimpleNamespace(time=lambda: 1000.0)
    monkeypatch.setattr(module, 'time', clock)
    db = DB(tmp_path / 'identity.db')
    await db.init()
    try:
        resolver = IdentityResolver(db)
        await resolver.resolve(Platform.QQ, 'person')
        clock.time = lambda: 1030.0
        assert (await resolver.resolve(Platform.QQ, 'person')).last_active_at == 1000.0
        assert (await db.query_one('SELECT last_active_at FROM persons'))['last_active_at'] == 1000.0
        clock.time = lambda: 1060.0
        assert (await resolver.resolve(Platform.QQ, 'person')).last_active_at == 1060.0
        assert (await db.query_one('SELECT last_active_at FROM persons'))['last_active_at'] == 1060.0
    finally:
        await db.close()
