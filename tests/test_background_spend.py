"""后台记忆任务相同输入只自动付费一次，使用真实 SQLite 验证跨实例去重。"""
import asyncio
import json

import pytest

from botheart.memory import MemoryConsolidator, MemoryStore
from botheart.schemas.memory import MemoryEntry, MemoryKind


class RecordingLLM:
    mock = False
    base_url = "https://provider.invalid/v1"
    api_key = "test-key"

    def __init__(self, outcome="success"):
        self.outcome = outcome
        self.prompts = []

    async def chat(self, messages, **kwargs):
        self.prompts.append(messages[0]["content"])
        await asyncio.sleep(0)
        if self.outcome == "error":
            raise RuntimeError("供应商错误")
        if self.outcome == "invalid":
            return "not json"
        if "画像" in messages[0]["content"]:
            summary = "喜欢咖啡" if "- 喜欢咖啡\n" in messages[0]["content"] else "喜欢茶"
            return json.dumps({"summary": summary, "preferences": [summary]}, ensure_ascii=False)
        return '[{"content":"喜欢茶","subject":"茶","importance":0.7}]'


async def seed_person(db, vector_offline):
    await db.execute("INSERT INTO persons(id,name) VALUES('p','小明')")
    store = MemoryStore(db, vector_offline)
    await store.add(MemoryEntry(person_id="p", kind=MemoryKind.CORE, content="喜欢茶"))
    return store


@pytest.mark.parametrize("outcome", ["success", "error", "invalid"])
async def test_identical_profile_input_only_calls_once_across_instances(db, vector_offline, outcome):
    store = await seed_person(db, vector_offline)
    llm = RecordingLLM(outcome)
    one = MemoryConsolidator(db, store, llm)
    two = MemoryConsolidator(db, store, llm)
    await asyncio.gather(one.update_profiles(["p", "p"]), two.update_profiles(["p"]))
    await MemoryConsolidator(db, store, llm).update_profiles(["p"])
    assert len(llm.prompts) == 1
    if outcome == "success":
        assert (await db.query_one("SELECT summary FROM person_profiles WHERE person_id='p'"))["summary"] == "喜欢茶"


async def test_profile_changed_content_and_removed_memory_refresh_once(db, vector_offline):
    store = await seed_person(db, vector_offline)
    llm = RecordingLLM()
    con = MemoryConsolidator(db, store, llm)
    await con.update_profiles(["p"])
    await db.execute("UPDATE memories SET content='喜欢咖啡' WHERE person_id='p'")
    await con.update_profiles(["p"])
    await db.execute("UPDATE memories SET importance=0.2,access_count=9 WHERE person_id='p'")
    await con.update_profiles(["p"])
    assert len(llm.prompts) == 2
    assert "喜欢咖啡" in llm.prompts[-1]
    await db.execute("DELETE FROM memories WHERE person_id='p'")
    await con.update_profiles(["p"])
    assert await db.query_one("SELECT * FROM person_profiles WHERE person_id='p'") is None
    assert len(llm.prompts) == 2


async def test_profile_returning_to_previous_input_reuses_correct_result(db, vector_offline):
    store = await seed_person(db, vector_offline)
    llm = RecordingLLM()
    con = MemoryConsolidator(db, store, llm)
    for text in ["喜欢茶", "喜欢咖啡", "喜欢茶"]:
        await db.execute("UPDATE memories SET content=? WHERE person_id='p'", (text,))
        await con.update_profiles(["p"])
        row = await db.query_one("SELECT summary FROM person_profiles WHERE person_id='p'")
        assert row["summary"] == text
    assert len(llm.prompts) == 2


async def test_summary_same_source_not_paid_again_after_failure(db, vector_offline):
    store = MemoryStore(db, vector_offline)
    llm = RecordingLLM("error")
    msgs = [{"id": "m", "role": "user", "content": "喜欢茶", "ts": 1}]
    for _ in range(3):
        await MemoryConsolidator(db, store, llm)._summarize_channel("qq:private:p", msgs, "p")
    assert len(llm.prompts) == 1


async def test_consolidation_after_interruption_does_not_duplicate_ingested_memory(db, vector_offline):
    store = MemoryStore(db, vector_offline)
    llm = RecordingLLM()
    con = MemoryConsolidator(db, store, llm)
    turns = [{"id": "m", "role": "user", "sender_id": "p", "content": "记住我喜欢茶"}]
    await con.ingest_conversation("qq:private:p", turns, {"p"})
    await con.ingest_conversation("qq:private:p", turns, {"p"})
    rows = await db.query("SELECT * FROM memories WHERE source_message_id='m'")
    assert len(rows) == 1
