"""共享测试夹具。"""
import pytest

from botheart.core.db import DB
from botheart.core.llm import LLMClient


@pytest.fixture
async def db(tmp_path):
    d = DB(tmp_path / "test.db")
    await d.init()
    yield d
    await d.close()


@pytest.fixture
def llm_mock():
    """无 key 的 mock LLM（流式/工具/向量全部可用）。"""
    return LLMClient("", "", mock=True)


@pytest.fixture
def vector_offline():
    """连不上的向量库 → available=False，走 SQLite 降级路径。"""
    from botheart.memory import VectorStore

    return VectorStore("test_col", "http://127.0.0.1:1", embed_fn=lambda texts: None)


@pytest.fixture
def vector_online():
    """可用的假向量库：记录 upsert，search 按固定相似度返回。"""
    from botheart.memory import VectorStore

    async def fake_embed(texts):
        return [[0.1, 0.2, 0.3]] * len(texts)

    store = VectorStore("test_col", "http://127.0.0.1:1", embed_fn=fake_embed)
    store.available = True
    store._dim = 3
    store.upserted: list[tuple[str, dict]] = []
    original_upsert = store.upsert

    async def fake_upsert(id, vector, payload):
        store.upserted.append((id, payload))
        await original_upsert(id, vector, payload)

    store.upsert = fake_upsert
    store.fake_hits: list[dict] = []

    async def fake_search(vector, limit):
        return list(store.fake_hits)

    store.search = fake_search
    return store


@pytest.fixture
async def mem_stack(db, llm_mock, vector_offline):
    """记忆三件套：store + recall + consolidator。"""
    from botheart.memory import MemoryRecallService, MemoryStore

    store = MemoryStore(db, vector_offline)
    recall = MemoryRecallService(db, store, vector_offline)
    return store, recall
