"""Wave 3 resilience, LLM, guardrails, memory, vector, YSU, bedtime & UI regression tests."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from botheart.agent.emotion import EmotionEngine
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agentmeter.client import AgentMeterClient, AgentMeterError
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.guardrails.pricing import catalog_prices
from botheart.guardrails.service import GuardrailBlocked, GuardrailService
from botheart.identity.bedtime_presence import record_bedtime_presence, should_suppress_bedtime_reminder
from botheart.memory.consolidate import _sanitize_generated_profile
from botheart.memory.vector import VectorStore
from botheart.sandbox.runner import truncate


def test_sandbox_runner_truncate_keeps_multibyte_utf8_within_64kib():
    raw_bytes = ("中" * 30000).encode("utf-8")[:65536]  # cuts mid-character
    decoded = raw_bytes.decode("utf-8", errors="replace")
    assert len(decoded.encode("utf-8")) > 65536
    clamped = truncate(decoded)
    assert len(clamped.encode("utf-8")) <= 65536


def test_orchestrator_tool_outcome_detects_ok_false():
    assert AgentOrchestrator._tool_outcome('{"ok": false, "error": ""}') == "failed"
    assert AgentOrchestrator._tool_outcome('{"ok": true, "output": "done"}') == "succeeded"


def test_guardrails_pricing_accepts_null_optional_fields():
    payload = {
        "data": [{
            "id": "demo/model",
            "pricing": {
                "prompt": "0.000001",
                "completion": "0.000002",
                "input_cache_read": None,
                "image": None,
                "request": None,
            },
        }],
    }
    rows, warnings = catalog_prices("https://openrouter.ai/api/v1", [("demo/model", "chat")], payload, "7.2")
    assert len(rows) == 1
    assert rows[0]["model"] == "demo/model"


async def test_guardrails_clears_stale_reported_cost_and_requires_asr_per_request(tmp_path):
    svc = GuardrailService(tmp_path)
    svc.set_prices([
        {
            "provider": "https://openrouter.ai/api/v1",
            "model": "m1",
            "operation": "chat",
            "currency": "USD",
            "cny_per_unit": "7.2",
            "input_per_million": "1",
            "cached_input_per_million": "1",
            "output_per_million": "2",
        },
        {
            "provider": "https://api.example.com/v1",
            "model": "whisper-1",
            "operation": "asr",
            "currency": "USD",
            "cny_per_unit": "7.2",
            "input_per_million": "1",
            "cached_input_per_million": "1",
            "output_per_million": "1",
        },
    ])
    # 1_000_000 tokens * $1/M * 7.2 = 7.2 CNY > THRESHOLD_CNY -> MUST trip GuardrailBlocked (no stale 0-cost bypass!)
    with pytest.raises(GuardrailBlocked):
        async with svc.request("https://openrouter.ai/api/v1", "m1", "chat") as call:
            call.record_usage({"cost": 0, "prompt_tokens": 10, "completion_tokens": 0})
            assert call.cost() == 0
            call.record_usage({"prompt_tokens": 1_000_000, "completion_tokens": 0})
            assert call.reported_cost is None
            assert call.cost() is not None and call.cost() > 0

    svc2 = GuardrailService(tmp_path / "asr")
    svc2.set_prices([{
        "provider": "https://api.example.com/v1",
        "model": "whisper-1",
        "operation": "asr",
        "currency": "USD",
        "cny_per_unit": "7.2",
        "input_per_million": "1",
        "cached_input_per_million": "1",
        "output_per_million": "1",
    }])
    with pytest.raises(GuardrailBlocked):
        async with svc2.request("https://api.example.com/v1", "whisper-1", "asr"):
            pass


async def test_llm_stream_tools_handles_none_index_and_repeated_id_name():
    llm = LLMClient("https://api.example.com/v1", "test-key")
    llm.mock = False

    def _chunk(tc_index, tc_id, tc_name, tc_args, finish_reason=None, usage=None):
        fn = SimpleNamespace(name=tc_name, arguments=tc_args)
        tc = SimpleNamespace(index=tc_index, id=tc_id, function=fn)
        delta = SimpleNamespace(tool_calls=[tc], content=None)
        choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
        return SimpleNamespace(choices=[choice], usage=usage)

    async def _fake_stream(**kwargs):
        yield _chunk(None, "call_1", "calc", '{"a":')
        yield _chunk(None, None, None, '1}')
        yield _chunk(0, "call_1", "calc", '', finish_reason="tool_calls", usage={"prompt_tokens": 50, "completion_tokens": 10})

    llm._client = SimpleNamespace()
    llm._create_stream = _fake_stream
    events = [ev async for ev in llm.stream_chat_with_tools([{"role": "user", "content": "hi"}], tools=[])]
    tc_events = [v for k, v in events if k == "tool_calls"]
    assert len(tc_events) == 1
    assert tc_events[0][0]["id"] == "call_1"
    assert tc_events[0][0]["name"] == "calc"
    assert json.loads(tc_events[0][0]["arguments"]) == {"a": 1}


def test_profile_sanitizer_preserves_earliest_core_facts_and_strips_extra_keys():
    facts = [{"content": f"fact-{i}", "source_ids": [f"m{i}"], "extra_junk": 1} for i in range(25)]
    profile = {"facts": facts, "judgments": [], "relationship_notes": [], "unexpected_root": True}
    sanitized = _sanitize_generated_profile(
        profile,
        fact_source_ids={f"m{i}" for i in range(25)},
        offered_source_ids={f"m{i}" for i in range(25)},
    )
    assert set(sanitized) == {"facts", "judgments", "relationship_notes"}
    assert len(sanitized["facts"]) == 20
    # Earliest foundational facts are preserved instead of evicted by [-20:]
    assert sanitized["facts"][0]["content"] == "fact-0"
    assert sanitized["facts"][-1]["content"] == "fact-24"
    assert all(set(x) == {"content", "source_ids"} for x in sanitized["facts"])


async def test_bedtime_manual_sleep_at_2300_suppresses_2350_reminder(tmp_path):
    db = DB(tmp_path / "bed.db")
    await db.init()
    try:
        t_2300 = datetime(2026, 12, 16, 23, 0).timestamp()
        t_2350 = datetime(2026, 12, 16, 23, 50).timestamp()
        await record_bedtime_presence(
            db, "qqbot:private:1", enabled=True, in_use=False, manual_sleep=True, now=t_2300
        )
        ok, reason = await should_suppress_bedtime_reminder(
            db, "qqbot:private:1", {"kind": "recurring", "time_of_day": "23:50", "content": "该早睡了"}, now=t_2350
        )
        assert ok is True and reason == "manual_sleep_confirmed"
    finally:
        await db.close()


async def test_emotion_engine_lru_eviction_clears_loaded_keys(tmp_path):
    db = DB(tmp_path / "emo.db")
    await db.init()
    try:
        eng = EmotionEngine(db=db)
        for i in range(515):
            ch = f"qq:private:u{i}"
            await eng._load(ch)
            eng._set_current(eng._default_state(), ch)
        assert len(eng._loaded_keys) <= 513
    finally:
        await db.close()


async def test_memory_store_backfill_isolates_poison_pill(tmp_path):
    from botheart.memory.store import MemoryStore
    from botheart.schemas.memory import MemoryEntry

    db = DB(tmp_path / "poison.db")
    await db.init()
    try:
        class _PoisonVector:
            available = True

            async def embed_fn(self, texts):
                if any("POISON" in t for t in texts):
                    raise RuntimeError("bad text")
                return [[0.1, 0.2, 0.3] for _ in texts]

            async def upsert(self, id, vector, payload):
                return True

            async def count(self):
                return 1

        store = MemoryStore(db, _PoisonVector())
        await db.execute("INSERT INTO memories(id,person_id,kind,content,created_at) VALUES('m_bad','p1','episodic','POISON',1)")
        await db.execute("INSERT INTO memories(id,person_id,kind,content,created_at) VALUES('m_good','p1','episodic','good text',2)")
        done = await store.backfill_vectors(limit=10)
        assert done == 1
        assert (await db.query_one("SELECT embedded_at FROM memories WHERE id='m_good'"))["embedded_at"] > 0
        assert (await db.query_one("SELECT embedded_at FROM memories WHERE id='m_bad'"))["embedded_at"] == 0
        # Poison row is backed off so next backfill skips it instead of burning quota
        assert await store.backfill_vectors(limit=10) == 0
    finally:
        await db.close()
