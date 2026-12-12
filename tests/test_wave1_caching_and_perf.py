"""Wave 1 缓存与热路径优化验证测试。"""
from __future__ import annotations

import json
import time
import types
from pathlib import Path

from botheart.agent.communication_feedback import CommunicationFeedback
from botheart.agent.emotion import EmotionEngine
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.persona import PersonaManager
from botheart.adapters.base import AdapterRegistry
from botheart.core.approval import ApprovalService
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.core.scheduler import SchedulerService
from botheart.guardrails import GuardrailService
from botheart.identity.resolver import IdentityResolver
from botheart.memory.consolidate import MemoryConsolidator
from botheart.memory.local_embed import LocalEmbedder
from botheart.memory.recall import MemoryRecallService
from botheart.memory.store import MemoryStore
from botheart.memory.vector import VectorStore
from botheart.plugins.base import PluginContext
from botheart.plugins.loader import PluginLoader
from botheart.sandbox.manager import SandboxManager
from botheart.schemas.memory import MemoryEntry, MemoryKind, MemoryRecall
from botheart.web.api import _read_log_tail


async def test_prompt_prefix_stable_across_turns_and_cached_tokens_recorded(tmp_path, monkeypatch):
    """连续两轮对话：system prompt 静态/准静态前缀字节级稳定，易变动态段严格后置；cached_prompt 正常记账。"""
    db = DB(tmp_path / "prefix.db")
    await db.init()
    try:
        llm = LLMClient(base_url="http://127.0.0.1:1/v1", api_key="")
        llm.mock = False
        captured_messages: list[list[dict]] = []

        async def fake_stream_with_tools(messages, tools, **kwargs):
            captured_messages.append([dict(m) for m in messages])
            yield "content", "收到"

        monkeypatch.setattr(llm, "stream_chat_with_tools", fake_stream_with_tools)

        bus = EventBus()
        adapters = AdapterRegistry()
        vector = VectorStore("test_col", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        store = MemoryStore(db, vector)
        approval = ApprovalService(db, bus)
        scheduler = SchedulerService(db, adapters)
        plugins = PluginLoader(db, lambda: PluginContext(
            bus=bus, db=db, llm=llm, adapters=adapters, memory_store=store, approval=approval,
            scheduler=scheduler,
        ))
        await plugins.load_all()
        orch = AgentOrchestrator(
            bus=bus, db=db, llm=llm, persona_mgr=PersonaManager(tmp_path / "persona.yaml"),
            emotion=EmotionEngine(), memory_store=store, recall_svc=MemoryRecallService(db, store, vector),
            consolidator=MemoryConsolidator(db, store, llm), plugins=plugins,
            sandbox=SandboxManager(enabled=False, image="", pool_size=0, timeout=30),
            identity=IdentityResolver(db), adapters=adapters, approval=approval,
        )
        await orch.start()
        try:
            assert await orch.handle_text("第一轮测试消息") == "收到"
            assert await orch.handle_text("第二轮测试消息") == "收到"
        finally:
            await orch.stop()

        assert len(captured_messages) == 2
        sys1 = captured_messages[0][0]["content"]
        sys2 = captured_messages[1][0]["content"]
        # 静态 + 准静态 system 前缀必须跨轮 100% 字节级一致，动态段后置在多轮历史之后以命中全量 KV Prefix Cache
        assert sys1 == sys2
        assert "# 当前时间" not in sys1
        assert "# 当前状态" not in sys1
        turn_ctx1 = captured_messages[0][-2]
        turn_ctx2 = captured_messages[1][-2]
        assert turn_ctx1["role"] == "system" and "# 当前时间" in turn_ctx1["content"]
        assert turn_ctx2["role"] == "system" and "# 当前时间" in turn_ctx2["content"]
        # 最新 user 消息正文保持纯净
        assert captured_messages[0][-1] == {"role": "user", "content": "第一轮测试消息"}
        assert captured_messages[1][-1] == {"role": "user", "content": "第二轮测试消息"}

        # 验证 cached_prompt 统计记录（支持 prompt_cache_hit_tokens 和 prompt_tokens_details.cached_tokens）
        llm._record_usage("m1", types.SimpleNamespace(
            prompt_tokens=1000,
            completion_tokens=100,
            total_tokens=1100,
            prompt_cache_hit_tokens=800,
        ))
        llm._record_usage("m1", types.SimpleNamespace(
            prompt_tokens=500,
            completion_tokens=50,
            total_tokens=550,
            prompt_tokens_details=types.SimpleNamespace(cached_tokens=300),
        ))
        snap = llm.usage_snapshot()["m1"]
        assert snap["prompt"] == 1500
        assert snap["cached_prompt"] == 1100
    finally:
        await db.close()


async def test_persona_manager_mtime_cache_and_guardrails_is_paused(tmp_path, monkeypatch):
    import yaml

    persona_file = tmp_path / "persona.yaml"
    pm = PersonaManager(persona_file)
    await pm.save(pm.get())
    parse_calls = 0
    orig_load = yaml.safe_load

    def counting_load(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(yaml, "safe_load", counting_load)
    # 首次 get 读取解析一次，二次 get 命中 (mtime_ns, size) 缓存不再解析
    pm._cache_key = None
    pm._cache_card = None
    c1 = pm.get()
    c2 = pm.get()
    assert c1.name == c2.name
    assert parse_calls == 1

    # build_system_prompt 静态规则在动态段之前，且 emotion=None 时不输出空段落
    prompt = pm.build_system_prompt(c1, None, "", "")
    assert "# 当前状态" not in prompt
    assert "# 当前时间" not in prompt
    assert "# 当前对话背景" not in prompt

    # guardrails.is_paused() O(1) 状态判定
    g = GuardrailService(tmp_path)
    assert g.is_paused() is False
    g._incident = {"id": "inc1", "reason": "test"}
    assert g.is_paused() is True
    g._incident = None
    assert g.is_paused() is False


async def test_local_embedder_async_init_with_cooldown(monkeypatch):
    embedder = LocalEmbedder("fake/model")
    attempts = 0

    def failing_init():
        nonlocal attempts
        attempts += 1
        raise RuntimeError("offline")

    monkeypatch.setattr(embedder, "_init_sync", failing_init)
    assert await embedder.embed(["你好世界"]) is None
    assert await embedder.embed(["再次尝试"]) is None
    assert attempts == 1, "失败后在冷却期内不应反复阻塞重试初始化"


async def test_recall_embed_lru_cache_and_batch_store_ops(tmp_path):
    db = DB(tmp_path / "recall.db")
    await db.init()
    try:
        embed_calls: list[list[str]] = []

        async def fake_embed(texts: list[str]) -> list[list[float]]:
            embed_calls.append(list(texts))
            return [[0.5, 0.5] for _ in texts]

        vector = VectorStore("test_col", "http://127.0.0.1:1", embed_fn=fake_embed)
        vector.available = True

        store = MemoryStore(db, vector)
        m1 = MemoryEntry(id="m1", person_id="p1", kind=MemoryKind.SEMANTIC, content="喜欢蓝莓", importance=0.8)
        m2 = MemoryEntry(id="m2", person_id="p1", kind=MemoryKind.SEMANTIC, content="常喝拿铁", importance=0.7)
        await db.execute(
            "INSERT INTO memories(id,person_id,kind,content,importance,created_at,last_access_at,access_count,status)"
            " VALUES (?,?,?,?,?,?,?,?,?),(?,?,?,?,?,?,?,?,?)",
            (m1.id, m1.person_id, m1.kind.value, m1.content, m1.importance, 100.0, 100.0, 0, "active",
             m2.id, m2.person_id, m2.kind.value, m2.content, m2.importance, 100.0, 100.0, 0, "active"),
        )

        async def fake_search(vec, k, person_ids=None):
            return [{"id": "m1", "score": 0.9}, {"id": "m2", "score": 0.85}]

        vector.search = fake_search  # type: ignore[method-assign]
        recall_svc = MemoryRecallService(db, store, vector)

        # 单字查询直接跳过嵌入
        assert await recall_svc.embed_query("嗯") == []
        assert len(embed_calls) == 0

        # 相同查询两次命中 LRU 缓存，只调用 1 次 embed_fn
        v1 = await recall_svc.embed_query("喜欢喝什么")
        v2 = await recall_svc.embed_query("喜欢喝什么")
        assert v1 == v2 == [0.5, 0.5]
        assert len(embed_calls) == 1

        # get_many 与 touch_many 批量生效
        hits = await recall_svc.recall(MemoryRecall(person_id="p1", query="喜欢喝什么", limit=5))
        assert {h.id for h in hits} == {"m1", "m2"}
        rows = await db.query("SELECT id, access_count FROM memories ORDER BY id")
        assert rows == [{"id": "m1", "access_count": 1}, {"id": "m2", "access_count": 1}]
    finally:
        await db.close()


async def test_communication_feedback_keep_preserves_revision(tmp_path):
    db = DB(tmp_path / "cf.db")
    await db.init()
    try:
        async def fake_judge(messages, **kwargs):
            return json.dumps({"action": "keep"}, ensure_ascii=False)

        cf = CommunicationFeedback(db, types.SimpleNamespace(chat=fake_judge))
        await cf.initialize()
        now = time.time()
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,sender_id,content,ts) VALUES (?,?,?,?,?,?)",
            ("msg0", "qq:private:1", "user", "1", "请简洁回答", now - 60),
        )
        await db.execute(
            "INSERT INTO communication_feedback(person_id,channel_key,scope,revision,active,feedback,"
            "source_message_id,source_text,created_at,updated_at,last_seen_at,invalidated_reason)"
            " VALUES ('p1','qq:private:1','conversation',3,1,'回答简洁直接','msg0','请简洁回答',?,?,?,'')",
            (now - 60, now - 60, now - 60),
        )
        await cf.context("p1", "qq:private:1", "msg1", "好的收到", [])
        row = await db.query_one("SELECT revision, updated_at, last_seen_at FROM communication_feedback WHERE person_id='p1'")
        assert row["revision"] == 3, "keep 路径不应无意义递增 revision 破坏下游缓存"
        assert row["last_seen_at"] >= now
    finally:
        await db.close()


def test_read_log_tail_reverse_seek(tmp_path):
    log_file = tmp_path / "bot.log"
    lines = [f"2026-12-10 line-{i:04d} 中文日志内容" for i in range(1500)]
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    tail = _read_log_tail(log_file, 5)
    assert tail.splitlines() == lines[-5:]
    assert _read_log_tail(log_file, 0) == ""
    assert _read_log_tail(tmp_path / "missing.log", 10) == ""
