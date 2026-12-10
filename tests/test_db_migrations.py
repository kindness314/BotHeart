import asyncio
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from botheart.core import db as db_module
from botheart.core.db import DB


def _legacy_db(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript('''
            CREATE TABLE messages (id TEXT PRIMARY KEY, channel_key TEXT, role TEXT, content TEXT, ts REAL);
            INSERT INTO messages VALUES ('old', 'qq:private:fixture', 'user', 'history', 23);
            INSERT INTO messages VALUES ('new', 'qq:private:fixture', 'user', 'pending', 24);
            CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO kv VALUES ('last_consolidated_ts', '23');
            CREATE TABLE scheduled_tasks (id TEXT PRIMARY KEY, channel_key TEXT, kind TEXT, content TEXT);
            INSERT INTO scheduled_tasks VALUES ('reminder', 'qq:private:fixture', 'once', 'reminder text');
        ''')


async def test_fresh_db_reaches_latest_version(tmp_path):
    db = DB(tmp_path / 'fresh.db')
    try:
        await db.init()
        assert await db.query_one('PRAGMA user_version') == {'user_version': 7}
        assert await db.query_one("SELECT name FROM sqlite_schema WHERE name='companion_attachments'")
        indexes = {row['name'] for row in await db.query('PRAGMA index_list(messages)')}
        assert {'idx_messages_chan_pmid', 'idx_messages_pmid', 'idx_messages_unconsolidated',
                'idx_messages_sender_chan', 'idx_messages_archived_role_ts'} <= indexes
        mem_indexes = {row['name'] for row in await db.query('PRAGMA index_list(memories)')}
        assert {'idx_memories_source_lookup', 'idx_memories_person_status_imp',
                'idx_memories_person_kind_subj', 'idx_memories_source_type_chan'} <= mem_indexes
        assert not (tmp_path / 'backups').exists()
    finally:
        await db.close()


async def test_legacy_db_migrates_with_backfill_and_pre_upgrade_snapshot(tmp_path):
    path = tmp_path / 'legacy.db'
    _legacy_db(path)
    db = DB(path)
    try:
        await db.init()
        assert await db.query_one('PRAGMA user_version') == {'user_version': 7}
        assert await db.query('SELECT content, consolidated_at, experience_skip FROM messages ORDER BY ts') == [
            {'content': 'history', 'consolidated_at': 1.0, 'experience_skip': 1},
            {'content': 'pending', 'consolidated_at': 0.0, 'experience_skip': 1},
        ]
        assert await db.query_one('SELECT content, created_by_id FROM scheduled_tasks') == {
            'content': 'reminder text', 'created_by_id': '',
        }
        assert await db.query_one("SELECT name FROM sqlite_schema WHERE name='idx_reading_reviews_candidate'")
        await db.execute("INSERT INTO messages(id,channel_key,role,content,ts) VALUES('later','channel','user','later',22)")
        await db.init()
        assert await db.query_one("SELECT experience_skip FROM messages WHERE id='later'") == {'experience_skip': 0}
    finally:
        await db.close()
    snapshot, = (tmp_path / 'backups').glob('pre-migrate-v0-*.db')
    with closing(sqlite3.connect(snapshot)) as reader:
        assert reader.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
        assert reader.execute('PRAGMA user_version').fetchone() == (0,)
        assert reader.execute('SELECT content FROM messages ORDER BY ts').fetchall() == [('history',), ('pending',)]
        assert 'consolidated_at' not in {row[1] for row in reader.execute('PRAGMA table_info(messages)')}


async def test_legacy_decay_restore_uses_only_recorded_baselines(tmp_path, monkeypatch):
    db = DB(tmp_path / 'memory.db')
    with monkeypatch.context() as patch:
        patch.setattr(db_module, '_MIGRATIONS', db_module._MIGRATIONS[:2])
        await db.init()
    try:
        await db.execute("INSERT INTO memories(id,person_id,kind,content,source_type,importance,confidence) VALUES "
                         "('summary','p','semantic','summary','summary',0.05,0.73),"
                         "('compaction','p','semantic','compaction','compaction',0.1,1),"
                         "('manual','p','semantic','manual','manual',0.08,1),"
                         "('unknown','p','episodic','old text','',0.15,1)")
        await db.init()
        rows = await db.query('SELECT id, importance FROM memories')
        assert {row['id']: row['importance'] for row in rows} == {
            'summary': 0.73, 'compaction': 0.6, 'manual': 0.08, 'unknown': 0.15,
        }
    finally:
        await db.close()


async def test_failed_migration_rolls_back_schema_and_can_retry(tmp_path, monkeypatch):
    path = tmp_path / 'legacy.db'
    _legacy_db(path)
    db = DB(path)
    with monkeypatch.context() as patch:
        patch.setattr(db_module, '_SCHEMA', db_module._SCHEMA + '\nCREATE TABL broken(id);\n')
        try:
            with pytest.raises(sqlite3.OperationalError, match='syntax error'):
                await db.init()
            with pytest.raises(RuntimeError):
                _ = db.conn
            with closing(sqlite3.connect(path)) as reader:
                assert reader.execute('PRAGMA user_version').fetchone() == (0,)
                assert reader.execute("SELECT name FROM sqlite_schema WHERE name='persons'").fetchone() is None
                assert reader.execute('SELECT content FROM messages ORDER BY ts').fetchall() == [('history',), ('pending',)]
        finally:
            await db.close()
    await db.init()
    try:
        assert await db.query_one('PRAGMA user_version') == {'user_version': 7}
    finally:
        await db.close()


async def test_failed_second_migration_keeps_committed_first_version(tmp_path, monkeypatch):
    async def broken_migration(db, conn):
        await conn.execute('CREATE TABLE undone (id TEXT)')
        await conn.execute("UPDATE kv SET value='changed' WHERE key='fixture'")
        await conn.execute('SELECT missing_column FROM undone')

    path = tmp_path / 'upgrade.db'
    db = DB(path)
    with monkeypatch.context() as patch:
        patch.setattr(db_module, '_MIGRATIONS', db_module._MIGRATIONS[:1])
        await db.init()
        await db.kv_set('fixture', 'saved')
        await db.close()

    with monkeypatch.context() as patch:
        patch.setattr(db_module, '_MIGRATIONS', (*db_module._MIGRATIONS[:1], (2, 'broken', broken_migration)))
        with pytest.raises(sqlite3.OperationalError, match='missing_column'):
            await db.init()

    snapshot, = (tmp_path / 'backups').glob('pre-migrate-v1-*.db')
    for candidate in (path, snapshot):
        with closing(sqlite3.connect(candidate)) as reader:
            assert reader.execute('PRAGMA user_version').fetchone() == (1,)
            assert reader.execute("SELECT value FROM kv WHERE key='fixture'").fetchone() == ('saved',)
            assert reader.execute("SELECT name FROM sqlite_schema WHERE name='undone'").fetchone() is None

    try:
        await db.init()
        assert await db.query_one('PRAGMA user_version') == {'user_version': 7}
        assert await db.kv_get('fixture') == 'saved'
    finally:
        await db.close()


async def test_concurrent_fresh_starts_enter_wal(tmp_path):
    path = tmp_path / 'fresh.db'
    instances = [DB(path) for _ in range(6)]
    try:
        await asyncio.wait_for(asyncio.gather(*(db.init() for db in instances)), timeout=4)
        for db in instances:
            assert await db.query_one('PRAGMA journal_mode') == {'journal_mode': 'wal'}
        assert await db.query_one('PRAGMA user_version') == {'user_version': 7}
    finally:
        await asyncio.gather(*(db.close() for db in instances))


async def test_concurrent_initializers_preserve_committed_wal_data(tmp_path):
    path = tmp_path / 'legacy.db'
    _legacy_db(path)
    first, second = DB(path), DB(path)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute("INSERT INTO kv VALUES ('fixture', 'in WAL')")
        writer.commit()
        try:
            await asyncio.wait_for(asyncio.gather(first.init(), second.init()), timeout=4)
            assert await first.kv_get('fixture') == 'in WAL'
            assert await second.query_one('PRAGMA user_version') == {'user_version': 7}
        finally:
            await first.close()
            await second.close()
        snapshot, = (tmp_path / 'backups').glob('pre-migrate-v0-*.db')
        with closing(sqlite3.connect(snapshot)) as reader:
            assert reader.execute("SELECT value FROM kv WHERE key='fixture'").fetchone() == ('in WAL',)


async def test_newer_db_refused_without_schema_changes(tmp_path):
    path = tmp_path / 'future.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('PRAGMA user_version=99')
    db = DB(path)
    try:
        with pytest.raises(RuntimeError, match='99'):
            await db.init()
    finally:
        await db.close()
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (99,)
        assert conn.execute('SELECT name FROM sqlite_schema').fetchall() == []
        assert conn.execute('PRAGMA journal_mode').fetchone() == ('delete',)


def test_offline_verify_is_read_only_and_rejects_unusable_files(tmp_path):
    path = tmp_path / 'legacy #1.db'
    _legacy_db(path)
    command = [sys.executable, '-m', 'botheart.core.db', 'verify']
    original = path.read_bytes()
    valid = subprocess.run([*command, str(path)], capture_output=True, text=True, timeout=5)
    assert valid.returncode == 0, valid.stderr
    assert path.read_bytes() == original

    with closing(sqlite3.connect(path)) as conn:
        conn.execute('PRAGMA user_version=99')
    future = subprocess.run([*command, str(path)], capture_output=True, text=True, timeout=5)
    assert future.returncode != 0 and '99' in future.stderr

    path.write_bytes(b'not a database')
    corrupt = subprocess.run([*command, str(path)], capture_output=True, text=True, timeout=5)
    assert corrupt.returncode != 0
    missing = tmp_path / 'missing.db'
    assert subprocess.run([*command, str(missing)], capture_output=True, timeout=5).returncode != 0
    assert not missing.exists()


async def test_transaction_connection_reused_and_child_reads_committed_data(tmp_path):
    db = DB(tmp_path / 'transactions.db')
    await db.init()
    try:
        async with db.transaction():
            await db.execute('CREATE TEMP TABLE connection_local (value TEXT)')
            await db.execute("INSERT INTO connection_local VALUES ('kept')")
            await db.kv_set('uncommitted', 'new')
            assert await asyncio.create_task(db.kv_get('uncommitted')) is None
            async with db.transaction():
                assert await db.kv_get('uncommitted') == 'new'
        async with db.transaction():
            assert await db.query_one('SELECT value FROM connection_local') == {'value': 'kept'}
    finally:
        await db.close()


async def test_cancelled_transaction_rolls_back_before_waiter_uses_connection(tmp_path):
    db = DB(tmp_path / 'transactions.db')
    await db.init()
    entered = asyncio.Event()
    blocked = asyncio.Event()

    async def interrupted():
        async with db.transaction():
            await db.kv_set('rolled_back', 'fixture')
            entered.set()
            await blocked.wait()

    async def successor():
        async with db.transaction():
            assert await db.kv_get('rolled_back') is None
            await db.kv_set('committed', 'fixture')

    try:
        first = asyncio.create_task(interrupted())
        await asyncio.wait_for(entered.wait(), timeout=2)
        second = asyncio.create_task(successor())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(second, timeout=2)
        assert await db.kv_get('committed') == 'fixture'
    finally:
        await db.close()
