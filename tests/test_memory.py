"""记忆系统测试：存取、检索、重要性评分、固化衰减。"""
import time

from botheart.memory import MemoryConsolidator, MemoryStore
from botheart.schemas.memory import MemoryEntry, MemoryKind


async def test_add_and_query(db, vector_offline):
    store = MemoryStore(db, vector_offline)
    await store.add(MemoryEntry(person_id="p1", kind=MemoryKind.EPISODIC, content="今天一起吃了火锅", importance=0.8))
    entries = await store.query(person_id="p1")
    assert len(entries) == 1
    assert entries[0].content == "今天一起吃了火锅"


async def test_delete(db, vector_offline):
    store = MemoryStore(db, vector_offline)
    e = MemoryEntry(person_id="p1", content="要删掉的记忆", importance=0.5)
    await store.add(e)
    await store.delete(e.id)
    assert await store.get(e.id) is None


async def test_recall_prefers_high_importance(db, vector_offline):
    store = MemoryStore(db, vector_offline)
    await store.add(MemoryEntry(person_id="p1", content="无关紧要的小事", importance=0.2))
    await store.add(MemoryEntry(person_id="p1", content="她最怕黑", importance=0.9))
    from botheart.memory import MemoryRecallService
    recall = MemoryRecallService(db, store, vector_offline)
    results = await recall.recall(__import__("botheart.schemas.memory", fromlist=["MemoryRecall"]).MemoryRecall(query="", person_id="p1", limit=1))
    assert results[0].content == "她最怕黑"


async def test_ingest_remember_instruction_creates_core(db, llm_mock, vector_offline):
    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    turns = [{"role": "user", "content": "记住，我养了一只叫年糕的猫", "ts": time.time()}]
    entries = await con.ingest_conversation("ch1", turns, {"p1"})
    assert any(e.kind == MemoryKind.CORE for e in entries)


async def test_ingest_low_importance_skipped(db, llm_mock, vector_offline):
    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    turns = [{"role": "user", "content": "嗯", "ts": time.time()}]
    entries = await con.ingest_conversation("ch1", turns, {"p1"})
    assert entries == []


async def test_consolidation_decay_prunes(db, llm_mock, vector_offline):
    store = MemoryStore(db, vector_offline)
    con = MemoryConsolidator(db, store, llm_mock)
    old = time.time() - 31 * 86400
    await store.add(MemoryEntry(person_id="p1", kind=MemoryKind.EPISODIC, content="很久以前的琐事", importance=0.1, created_at=old))
    await store.add(MemoryEntry(person_id="p1", kind=MemoryKind.CORE, content="她叫小明", importance=0.9))
    # mock 模式下跳过 LLM 总结，只做衰减与清理
    await con.run_consolidation()
    remaining = await store.query(person_id="p1")
    contents = [e.content for e in remaining]
    assert "很久以前的琐事" not in contents
    assert "她叫小明" in contents
