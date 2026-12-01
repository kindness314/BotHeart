import time

import pytest
from httpx import ASGITransport, AsyncClient

from botheart.config import Settings, settings
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.memory import MemoryConsolidator, MemoryRecallService, MemoryStore, VectorStore
from botheart.schemas.memory import MemoryEntry, MemoryKind, MemoryRecall
from botheart.web import WebDeps, create_web_app


@pytest.fixture
async def memory(tmp_path, monkeypatch):
    db = DB(tmp_path / 'memory.db')
    await db.init()
    monkeypatch.setattr(settings, 'memory_delete_age_days', 30)
    monkeypatch.setattr(settings, 'memory_delete_importance', 0.12)
    monkeypatch.setattr(settings, 'memory_core_max', 1)
    vector = VectorStore('test', 'http://127.0.0.1:1', embed_fn=lambda texts: None)
    store = MemoryStore(db, vector)
    try:
        yield db, store, MemoryConsolidator(db, store, LLMClient('', '', mock=True))
    finally:
        await db.close()


async def test_consolidation_preserves_important_and_recently_recalled_memories(memory):
    db, store, consolidator = memory
    old = time.time() - 90 * 86400
    important = await store.add(MemoryEntry(person_id='p1', content='重要经历', importance=0.9, created_at=old))
    recent = await store.add(MemoryEntry(person_id='p1', content='常用经历', importance=0.1, created_at=old))
    stale = await store.add(MemoryEntry(person_id='p1', content='旧琐事', importance=0.1, created_at=old))
    await store.touch(recent.id)
    for _ in range(3):
        await consolidator.run_consolidation()
    rows = {row['id']: row for row in await db.query('SELECT id, importance, status FROM memories')}
    assert rows[important.id]['status'] == 'active'
    assert rows[important.id]['importance'] == pytest.approx(0.9)
    assert rows[recent.id]['status'] == 'active'
    assert rows[stale.id]['status'] == 'archived'


async def test_core_retention_is_per_person_and_protects_manual_entries(memory):
    db, store, consolidator = memory
    protected = await store.add(MemoryEntry(person_id='p1', kind=MemoryKind.CORE, content='手工记录', source_type='manual'))
    legacy_manual = await store.add(MemoryEntry(
        person_id='p1', kind=MemoryKind.CORE, content='旧手工记录', importance=1,
    ))
    important = await store.add(MemoryEntry(
        person_id='p1', kind=MemoryKind.CORE, content='重要事实', importance=0.9, source_message_id='legacy',
    ))
    expendable = await store.add(MemoryEntry(
        person_id='p1', kind=MemoryKind.CORE, content='次要事实', importance=0.4,
        source_type='ingest', source_message_id='p1-fact',
    ))
    other = await store.add(MemoryEntry(
        person_id='p2', kind=MemoryKind.CORE, content='他人的记忆',
        source_type='ingest', source_message_id='p2-fact',
    ))
    await consolidator.run_consolidation()
    rows = {row['id']: row['status'] for row in await db.query('SELECT id, status FROM memories')}
    assert rows == {
        protected.id: 'active', legacy_manual.id: 'active', important.id: 'active',
        expendable.id: 'archived', other.id: 'active',
    }


async def test_disabled_qq_chat_cannot_seed_long_term_memory(memory):
    db, _, consolidator = memory
    await db.kv_set('qq:private:allowed', '0')
    for sender in ('allowed', 'denied'):
        await db.execute(
            'INSERT INTO messages(id, channel_key, role, sender_id, content, ts) VALUES (?,?,?,?,?,?)',
            (sender, f'qq:private:{sender}', 'user', sender, f'记住，我家的猫叫{sender}', time.time()),
        )
    await consolidator.run_consolidation()
    rows = await db.query('SELECT source_channel FROM memories')
    assert [row['source_channel'] for row in rows] == ['qq:private:allowed']


async def test_private_memory_commands_keep_global_scope_separate(memory):
    from botheart.plugins.base import PluginContext
    from botheart.plugins.builtin.notes import _notes
    from botheart.plugins.builtin.remember import _forget
    from botheart.schemas.message import ChatChannel, ChatMessage, ChannelType, Platform

    db, store, _ = memory
    public = await store.add(MemoryEntry(person_id='global', kind=MemoryKind.CORE, content='全局测试记录'))
    personal = await store.add(MemoryEntry(person_id='p1', kind=MemoryKind.CORE, content='本人测试记录'))
    ctx = PluginContext(bus=None, db=db, llm=None, adapters=None, memory_store=store)
    channel = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id='p1')
    msg = ChatMessage(platform=Platform.QQ, channel=channel, sender_id='p1', sender_name='测试')
    notes = await _notes(ctx, msg, '')
    assert personal.content in notes and public.content not in notes
    await _forget(ctx, msg, '测试记录')
    assert await store.get(public.id) is not None
    assert await store.get(personal.id) is None

    async def is_owner(_):
        return True

    ctx.is_owner_fn = is_owner
    assert '确认' in await _forget(ctx, msg, '测试记录')
    assert await store.get(public.id) is not None
    late = await store.add(MemoryEntry(person_id='global', kind=MemoryKind.CORE, content='另一条测试记录'))
    await _forget(ctx, msg, '确认')
    assert await store.get(public.id) is None
    assert await store.get(late.id) is not None


async def test_late_message_is_ingested_and_plain_statement_is_not_a_command(memory):
    db, store, consolidator = memory
    channel = 'qq:private:allowed'
    await db.kv_set(channel, '0')
    sql = 'INSERT INTO messages(id,channel_key,role,sender_id,content,ts) VALUES (?,?,?,?,?,?)'
    await db.execute(sql, ('newer', channel, 'user', 'allowed', '记住，我养了一只猫', 100))
    await consolidator.run_consolidation()
    await db.execute(sql, ('late', channel, 'user', 'allowed', '记住，我还有一只狗', 90))
    await db.execute(sql, ('statement', channel, 'user', 'allowed', '其实我记住了这个公式', 101))
    await consolidator.run_consolidation()
    await consolidator.run_consolidation()
    rows = await db.query('SELECT source_message_id, content, kind FROM memories ORDER BY source_message_id')
    assert [(row['source_message_id'], row['kind']) for row in rows] == [('late', 'core'), ('newer', 'core')]


async def test_recall_considers_recently_used_memories_beyond_the_creation_shortlist(memory):
    db, store, _ = memory
    recall = MemoryRecallService(db, store, store.vector)
    now = time.time()
    old = await store.add(MemoryEntry(content='长期使用的事实', created_at=now - 90 * 86400, importance=0.6))
    for i in range(10):
        await store.add(MemoryEntry(content=f'较新的事实 {i}', created_at=now - 7 * 86400, importance=0.7))
    await store.touch(old.id)

    result, = await recall.recall(MemoryRecall(limit=1))
    assert result.id == old.id
    saved = await store.get(old.id)
    assert saved.importance == 0.6
    assert saved.access_count == 2
    filtered = await recall.recall(MemoryRecall(limit=1, min_importance=0.65))
    assert [item.importance for item in filtered] == [0.7]


@pytest.mark.parametrize(('channel', 'text', 'kind', 'content'), [
    ('qq:private:p1', '我记住了这个公式', None, None),
    ('qq:private:p1', '记住了', None, None),
    ('qq:private:p1', '记住，年糕', None, None),
    ('qq:private:p1', '对了，记住，我对花生过敏', MemoryKind.CORE, '我对花生过敏'),
    ('qq:group:g1', '记住，我对花生过敏', MemoryKind.EPISODIC, '记住，我对花生过敏'),
])
async def test_automatic_memory_instruction_preserves_channel_and_provenance(memory, channel, text, kind, content):
    _, store, consolidator = memory
    await consolidator.ingest_conversation(channel, [{'id': 'turn', 'sender_id': 'p1', 'content': text}], {'p1'})
    saved = await store.query(person_id='p1')
    if kind is None:
        assert saved == []
    else:
        item, = saved
        assert (item.kind, item.content, item.source_type, item.source_channel, item.source_message_id) == (
            kind, content, 'ingest', channel, 'turn',
        )


async def test_owner_can_restore_archived_memories_without_losing_provenance(memory):
    db, store, consolidator = memory
    config = Settings(admin_token='fixture-memory-owner', _env_file=None)
    app = create_web_app(WebDeps(db=db, llm=None, settings=config, memory=store))
    old = time.time() - 90 * 86400
    core = await store.add(MemoryEntry(
        person_id='p1', kind=MemoryKind.CORE, content='自动归档的核心事实', importance=0.4,
        source_type='ingest', source_channel='qq:private:p1', source_message_id='older',
    ))
    active = await store.add(MemoryEntry(
        person_id='p1', kind=MemoryKind.CORE, content='当前有效的核心事实', importance=0.9,
        source_type='ingest', source_channel='qq:private:p1', source_message_id='newer',
    ))
    episodic = await store.add(MemoryEntry(person_id='p1', content='闲置的旧事件', importance=0.1, created_at=old))
    superseded = await store.add(MemoryEntry(content='过期版本', status='superseded'))
    await consolidator.run_consolidation()
    assert {item.id for item in await store.query(person_id='p1', status='archived')} == {core.id, episodic.id}

    owner = {'Authorization': f'Bearer {config.admin_token}'}
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        assert (await client.post(f'/api/memories/{core.id}/restore')).status_code == 401
        for item in (core, episodic):
            response = await client.post(f'/api/memories/{item.id}/restore', headers=owner)
            assert response.status_code == 200
            assert response.json() == {'ok': True}
        assert (await client.post('/api/memories/unknown/restore', headers=owner)).status_code == 404
        for item in (active, superseded):
            assert (await client.post(f'/api/memories/{item.id}/restore', headers=owner)).status_code == 409

    await consolidator.run_consolidation()
    for item in (core, episodic, active, superseded):
        assert await store.get(item.id) == item
    assert await store.pending_vector_deletions([core.id, episodic.id]) == 0
