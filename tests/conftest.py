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
async def mem_stack(db, llm_mock, vector_offline):
    """记忆三件套：store + recall + consolidator。"""
    from botheart.memory import MemoryRecallService, MemoryStore

    store = MemoryStore(db, vector_offline)
    recall = MemoryRecallService(db, store, vector_offline)
    return store, recall
