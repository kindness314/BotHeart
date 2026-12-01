import asyncio
from types import SimpleNamespace

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, PointStruct, UpdateStatus, VectorParams

from botheart.core.db import DB
from botheart.guardrails import GuardrailBlocked
from botheart.memory import MemoryRecallService, MemoryStore, VectorStore
from botheart.schemas.memory import MemoryEntry, MemoryRecall


@pytest.fixture
async def memory(tmp_path):
    db = DB(tmp_path / 'memory.db')
    await db.init()
    client = AsyncQdrantClient(':memory:')
    await client.create_collection('memories', vectors_config=VectorParams(size=2, distance=Distance.COSINE))
    batches = []

    async def embed(texts):
        batches.append(len(texts))
        return [[0.0, 1.0] if text == 'SQLite only' else [1.0, 0.0] for text in texts]

    vector = VectorStore('memories', 'unused', embed)
    vector.client = client
    vector._dim = 2
    try:
        yield db, vector, batches
    finally:
        await client.close()
        await db.close()


async def test_backfill_is_bounded_and_resumes_from_durable_marks(memory):
    db, vector, batches = memory
    store = MemoryStore(db, vector)
    await db.execute(
        'INSERT INTO memories(id,person_id,kind,content,created_at) VALUES(?,?,?,?,?)',
        ('legacy', 'p1', 'episodic', 'Legacy fixture', 1),
    )
    for i in range(34):
        await store.add(MemoryEntry(id=f'fixture-{i}', person_id='p1', content='Fixture text', created_at=i + 2))
    await store.add(MemoryEntry(id='archived', person_id='p1', content='Archived fixture', status='archived'))
    assert not batches

    vector.available = True
    assert await store.backfill_vectors(limit=33) == 33
    assert batches == [32, 1]
    assert (await db.query_one('SELECT embedded_at FROM memories WHERE id=?', ('legacy',)))['embedded_at'] > 0

    restarted_db = DB(db.path)
    await restarted_db.init()
    try:
        restarted = MemoryStore(restarted_db, vector)
        assert await restarted.backfill_vectors() == 2
        assert await restarted.backfill_vectors() == 0
    finally:
        await restarted_db.close()
    assert batches == [32, 1, 2]
    points, _ = await vector.client.scroll('memories', limit=36)
    assert len(points) == 35
    assert all(set(point.payload) == {'memory_id', 'person_id'} for point in points)


async def test_backfill_preserves_pending_rows_when_guarded(memory, monkeypatch):
    db, vector, _ = memory
    store = MemoryStore(db, vector)
    entry = await store.add(MemoryEntry(content='Guarded fixture'))
    vector.available = True

    async def block_embedding(texts):
        raise GuardrailBlocked('fixture blocked')

    with monkeypatch.context() as scoped:
        scoped.setattr(vector, 'embed_fn', block_embedding)
        with pytest.raises(GuardrailBlocked):
            await store.backfill_vectors()
    assert (await db.query_one('SELECT embedded_at FROM memories WHERE id=?', (entry.id,)))['embedded_at'] == 0
    assert await store.backfill_vectors() == 1


async def test_rejected_upsert_keeps_edited_row_pending(memory, monkeypatch):
    db, vector, _ = memory
    vector.available = True
    store = MemoryStore(db, vector)
    entry = await store.add(MemoryEntry(person_id='p1', content='Original fixture'))

    async def acknowledge(**kwargs):
        assert kwargs['wait'] is True
        return SimpleNamespace(status=UpdateStatus.ACKNOWLEDGED)

    entry.content = 'SQLite only'
    entry.person_id = 'p2'
    with monkeypatch.context() as scoped:
        scoped.setattr(vector.client, 'upsert', acknowledge)
        await store.update(entry)
        assert (await db.query_one('SELECT embedded_at FROM memories WHERE id=?', (entry.id,)))['embedded_at'] == 0
    assert await store.backfill_vectors() == 1
    assert await vector.search([0.0, 1.0], 1, person_ids=['p1']) == []
    hits = await vector.search([0.0, 1.0], 1, person_ids=['p2'])
    assert hits == [{'id': entry.id, 'score': pytest.approx(1.0)}]


async def test_deletion_outbox_rolls_back_and_retries_unconfirmed_removal(memory, monkeypatch):
    db, vector, _ = memory
    vector.available = True
    store = MemoryStore(db, vector)
    entry = await store.add(MemoryEntry(person_id='p1', content='Removal fixture'))

    with pytest.raises(ValueError, match='rollback fixture'):
        async with db.transaction():
            assert await store.delete_rows([entry.id]) == 1
            assert await store.pending_vector_deletions([entry.id]) == 1
            assert (await vector.search([1.0, 0.0], 1))[0]['id'] == entry.id
            raise ValueError('rollback fixture')
    assert await store.get(entry.id) is not None
    assert await store.pending_vector_deletions([entry.id]) == 0

    vector.available = False
    await store.delete(entry.id)
    assert await store.get(entry.id) is None
    vector.available = True

    async def acknowledge(**kwargs):
        assert kwargs['wait'] is True
        return SimpleNamespace(status=UpdateStatus.ACKNOWLEDGED)

    with monkeypatch.context() as scoped:
        scoped.setattr(vector.client, 'delete', acknowledge)
        assert await store.drain_vector_deletions(ids=[entry.id]) == 0
        assert await store.pending_vector_deletions([entry.id]) == 1

    restarted_db = DB(db.path)
    await restarted_db.init()
    try:
        restarted = MemoryStore(restarted_db, vector)
        assert await restarted.drain_vector_deletions() == 1
        assert await restarted.pending_vector_deletions([entry.id]) == 0
    finally:
        await restarted_db.close()
    assert await vector.search([1.0, 0.0], 1) == []


async def test_direct_sql_status_changes_keep_vector_in_sync(memory):
    db, vector, _ = memory
    vector.available = True
    store = MemoryStore(db, vector)
    entry = await store.add(MemoryEntry(person_id='p1', content='Status fixture'))

    await db.execute("UPDATE memories SET status='superseded' WHERE id=?", (entry.id,))
    assert await store.backfill_vectors() == 0
    assert await store.drain_vector_deletions() == 1
    assert await vector.search([1.0, 0.0], 1) == []

    await db.execute("UPDATE memories SET status='active' WHERE id=?", (entry.id,))
    assert await store.backfill_vectors() == 1
    assert (await vector.search([1.0, 0.0], 1))[0]['id'] == entry.id


async def test_recall_scopes_vector_candidates_and_rechecks_sql_channel_visibility(memory):
    db, vector, _ = memory
    vector.available = True
    store = MemoryStore(db, vector)
    channel = 'qq:group:one'
    target = await store.add(MemoryEntry(person_id='p1', content='Semantic match', importance=0.1, source_channel=channel))
    await store.add(MemoryEntry(person_id='p1', content='SQLite only', importance=1.0, source_channel=channel))
    await store.add(MemoryEntry(person_id='p1', content='Other group', importance=1.0, source_channel='qq:group:two'))
    await store.add(MemoryEntry(person_id='global', content='Private global', importance=1.0, source_channel='qq:private:p1'))
    for i in range(12):
        await store.add(MemoryEntry(person_id=f'other{i}', content='Other person', source_channel=channel))
    assert await vector.upsert(target.id, [0.9, 0.1], {'person_id': 'p1'})

    recall = MemoryRecallService(db, store, vector)
    results = await recall.recall(MemoryRecall(person_id='p1', query='fixture', limit=1), channel_key=channel)
    assert [entry.id for entry in results] == [target.id]


async def test_legacy_search_uses_person_filter_and_projects_legacy_payload(memory):
    _, vector, _ = memory
    vector.available = True
    client = vector.client
    await client.upsert('memories', points=[
        PointStruct(
            id='d68cc9bc-d253-4e07-930e-6d2c3b770bec', vector=[0.9, 0.1],
            payload={'memory_id': 'legacy', 'person_id': 'p1', 'content': 'Old fixture text'},
        ),
        PointStruct(
            id='f2deb300-050f-4241-bd0d-48d7d4221ce9', vector=[1.0, 0.0],
            payload={'memory_id': 'other', 'person_id': 'p2'},
        ),
    ])

    async def search(*, query_vector, **kwargs):
        return (await client.query_points(query=query_vector, **kwargs)).points

    vector.client = SimpleNamespace(search=search)
    hits = await vector.search([1.0, 0.0], 1, person_ids=['p1'])
    assert [hit['id'] for hit in hits] == ['legacy']
    assert set(hits[0]) == {'id', 'score'}


async def test_delete_committed_during_upsert_cannot_resurrect_recall(memory, monkeypatch):
    db, vector, _ = memory
    vector.available = True
    store = MemoryStore(db, vector)
    entry = MemoryEntry(person_id='p1', content='In-flight fixture')
    started = asyncio.Event()
    resume = asyncio.Event()
    original_upsert = vector.client.upsert

    async def delayed_upsert(**kwargs):
        started.set()
        await resume.wait()
        return await original_upsert(**kwargs)

    monkeypatch.setattr(vector.client, 'upsert', delayed_upsert)
    writing = asyncio.create_task(store.add(entry))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        assert await store.delete_rows([entry.id]) == 1
    finally:
        resume.set()
        await writing

    assert (await vector.search([1.0, 0.0], 1))[0]['id'] == entry.id
    recall = MemoryRecallService(db, store, vector)
    assert await recall.recall(MemoryRecall(person_id='p1', query='fixture')) == []
    assert await store.drain_vector_deletions(ids=[entry.id]) == 1
    assert await vector.search([1.0, 0.0], 1) == []
