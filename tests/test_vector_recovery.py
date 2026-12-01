import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ConnectError, Response
from qdrant_client import AsyncQdrantClient
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from qdrant_client.models import Distance, PointStruct, UpdateStatus, VectorParams

from botheart.guardrails import GuardrailBlocked
from botheart.memory import vector


async def test_vector_initialization_backs_off_and_recovers_after_failures(monkeypatch):
    clients = []
    now = 0.0
    monkeypatch.setattr(vector, 'monotonic', lambda: now, raising=False)

    class Client:
        def __init__(self, **_):
            clients.append(self)
            self.closed = False

        async def get_collections(self):
            if len(clients) <= 6:
                raise ConnectionError('fixture: service not ready')
            return SimpleNamespace(collections=[])

        async def create_collection(self, **_):
            return True

        async def close(self):
            self.closed = True

    async def embed(_):
        return [[1.0]]

    monkeypatch.setattr(vector, 'AsyncQdrantClient', Client)
    store = vector.VectorStore('fixture', 'http://127.0.0.1:1', embed)
    for attempt, delay in enumerate((60, 120, 240, 480, 600, 600), start=1):
        await store.init()
        assert not store.available and clients[-1].closed
        assert len(clients) == attempt
        now += delay - 1
        await store.init()
        assert len(clients) == attempt
        now += 1

    await store.init()
    assert store.available and store.client is clients[-1]
    assert len(clients) == 7


@pytest.mark.parametrize('named', [False, True])
async def test_incompatible_collection_is_preserved_and_compatible_retry_works(monkeypatch, named):
    qdrant = AsyncQdrantClient(':memory:')
    params = VectorParams(size=2, distance=Distance.COSINE)
    await qdrant.create_collection('fixture', vectors_config={'memory': params} if named else params)
    point = PointStruct(id=1, vector={'memory': [1.0, 0.0]} if named else [1.0, 0.0])
    await qdrant.upsert('fixture', points=[point])
    close = AsyncMock()
    remove = AsyncMock(wraps=qdrant.delete_collection)
    monkeypatch.setattr(qdrant, 'delete_collection', remove)
    monkeypatch.setattr(vector, 'AsyncQdrantClient', lambda **_: SimpleNamespace(
        get_collections=qdrant.get_collections,
        get_collection=qdrant.get_collection,
        create_collection=qdrant.create_collection,
        delete_collection=qdrant.delete_collection,
        close=close,
    ))
    now = 0.0
    monkeypatch.setattr(vector, 'monotonic', lambda: now, raising=False)
    probe = AsyncMock(return_value=[[1.0] * 64])
    store = vector.VectorStore('fixture', 'unused', probe)
    try:
        await store.init()
        assert not store.available
        close.assert_awaited_once()
        assert (await qdrant.count('fixture')).count == 1
        remove.assert_not_called()

        probe.return_value = [[1.0, 0.0]]
        now += 60
        await store.init()
        assert store.available is (not named)
        assert (await qdrant.count('fixture')).count == 1
        remove.assert_not_called()
    finally:
        await qdrant.close()


async def test_guardrail_failure_allows_immediate_retry_and_init_is_single_flight(monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def probe(_):
        if not entered.is_set():
            entered.set()
            await release.wait()
            raise GuardrailBlocked('fixture')
        return [[1.0]]

    client = SimpleNamespace(
        get_collections=AsyncMock(return_value=SimpleNamespace(collections=[])),
        create_collection=AsyncMock(return_value=True),
        close=AsyncMock(),
    )
    monkeypatch.setattr(vector, 'AsyncQdrantClient', lambda **_: client)
    store = vector.VectorStore('fixture', 'unused', probe)
    pending = asyncio.create_task(store.init())
    await entered.wait()
    try:
        await store.init()
        client.get_collections.assert_awaited_once()
    finally:
        release.set()
        with pytest.raises(GuardrailBlocked):
            await pending
    client.close.assert_awaited_once()

    await store.init()
    assert store.available


@pytest.mark.parametrize(('operation', 'failure'), [
    ('upsert', ResponseHandlingException(ConnectError('fixture: service lost'))),
    ('search', ConnectionError('fixture: service lost')),
    ('delete', UnexpectedResponse.for_response(Response(503))),
])
async def test_connection_loss_defers_retry_and_replaces_client(monkeypatch, operation, failure):
    now = 0.0
    monkeypatch.setattr(vector, 'monotonic', lambda: now, raising=False)
    clients = []

    def client_factory(**_):
        client = SimpleNamespace(
            get_collections=AsyncMock(return_value=SimpleNamespace(collections=[])),
            create_collection=AsyncMock(return_value=True),
            upsert=AsyncMock(return_value=SimpleNamespace(status=UpdateStatus.COMPLETED)),
            query_points=AsyncMock(),
            delete=AsyncMock(),
            close=AsyncMock(),
        )
        if not clients:
            rpc_name = 'query_points' if operation == 'search' else operation
            getattr(client, rpc_name).side_effect = failure
        clients.append(client)
        return client

    monkeypatch.setattr(vector, 'AsyncQdrantClient', client_factory)
    store = vector.VectorStore('fixture', 'unused', AsyncMock(return_value=[[1.0, 0.0]]))
    await store.init()
    assert store.available

    if operation == 'upsert':
        assert await store.upsert('memory', [1.0, 0.0], {'person_id': 'person'}) is False
    elif operation == 'search':
        assert await store.search([1.0, 0.0], 1) == []
    else:
        assert await store.delete(['memory']) is False
    assert not store.available and store.client is None
    clients[0].close.assert_awaited_once()

    now += 59
    await store.init()
    assert len(clients) == 1
    now += 1
    await store.init()
    assert len(clients) == 2
    assert store.available and store.client is clients[1]
    assert await store.upsert('memory', [1.0, 0.0], {'person_id': 'person'}) is True


async def test_wrong_vector_dimensions_are_rejected_before_qdrant_request(monkeypatch):
    client = SimpleNamespace(
        get_collections=AsyncMock(return_value=SimpleNamespace(collections=[])),
        create_collection=AsyncMock(return_value=True),
        upsert=AsyncMock(),
        query_points=AsyncMock(),
    )
    monkeypatch.setattr(vector, 'AsyncQdrantClient', lambda **_: client)
    store = vector.VectorStore('fixture', 'unused', AsyncMock(return_value=[[1.0, 0.0]]))
    await store.init()
    assert await store.upsert('memory', [1.0], {'person_id': 'person'}) is False
    assert await store.search([1.0], 1) == []
    client.upsert.assert_not_called()
    client.query_points.assert_not_called()
    assert store.available


async def test_background_retry_resumes_after_availability_changes(monkeypatch, tmp_path):
    from botheart.config import settings

    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    from botheart import main

    store = SimpleNamespace(available=False)
    ticks = []
    probes = []

    async def init():
        probes.append(len(ticks))
        store.available = True

    async def sleep(interval):
        ticks.append(interval)
        if len(ticks) == 2:
            store.available = False
        if len(ticks) == 3:
            raise asyncio.CancelledError

    store.init = init
    monkeypatch.setattr(main, 'asyncio', SimpleNamespace(sleep=sleep))
    with pytest.raises(asyncio.CancelledError):
        await main._initialize_vector(SimpleNamespace(vector=store))

    assert ticks == [60, 60, 60]
    assert probes == [0, 2]
