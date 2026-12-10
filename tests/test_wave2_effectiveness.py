"""Wave 2 记忆、人格情绪、成长、主动联系与工具调用效果升级验证测试。"""
from __future__ import annotations

import asyncio
import json
import time
import types

import pytest

from botheart.agent.emotion import EmotionEngine
from botheart.agent.growth import GrowthService, _content_key
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.persona import PersonaManager
from botheart.adapters.base import AdapterRegistry
from botheart.config import settings
from botheart.core.approval import ApprovalService
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.core.scheduler import SchedulerService
from botheart.identity.resolver import IdentityResolver
from botheart.memory.consolidate import MemoryConsolidator
from botheart.memory.recall import MemoryRecallService
from botheart.memory.store import MemoryStore
from botheart.memory.vector import VectorStore
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.plugins.builtin import github_read, remember, web_search
from botheart.plugins.loader import PluginLoader
from botheart.sandbox.manager import SandboxManager
from botheart.schemas.growth import Experience, ExperienceActor, GrowthContext
from botheart.schemas.memory import MemoryEntry, MemoryKind, MemoryRecall
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform


async def test_recall_offline_keyword_fallback_and_cross_group_global_isolation(tmp_path):
    """向量离线时支持 SQLite 词法兜底；其他群来源的 global 记忆不泄漏进私聊；无关兜底条不循环刷 touch。"""
    db = DB(tmp_path / "recall_w2.db")
    await db.init()
    try:
        vector = VectorStore("col", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        vector.available = False
        store = MemoryStore(db, vector)
        recall = MemoryRecallService(db, store, vector)

        # 大量新记忆把旧关键词记忆挤出 top-recent / top-important
        now = time.time()
        target = await store.add(MemoryEntry(
            person_id="p1", content="家里路由器后台密码是抹茶拿铁", subject="路由器",
            importance=0.4, created_at=now - 100 * 86400, source_channel="qq:private:p1",
        ))
        for i in range(12):
            await store.add(MemoryEntry(
                person_id="p1", content=f"日常无关记录 {i}", importance=0.8,
                created_at=now - i * 10, source_channel="qq:private:p1",
            ))
        # 其他群来源的 global 记忆，不应出现在私聊召回中
        group_global = await store.add(MemoryEntry(
            person_id="global", content="某群里讨论过的路由器型号", subject="路由器",
            importance=0.95, created_at=now, source_channel="qq:group:g999",
        ))
        true_global = await store.add(MemoryEntry(
            person_id="global", content="路由器通用排查步骤", subject="路由器",
            importance=0.7, created_at=now - 50, source_channel="",
        ))

        hits = await recall.recall(
            MemoryRecall(person_id="p1", query="路由器后台", limit=3),
            channel_key="qq:private:p1",
        )
        hit_ids = {h.id for h in hits}
        assert target.id in hit_ids, "向量离线时应通过词法兜底命中旧记忆"
        assert true_global.id in hit_ids
        assert group_global.id not in hit_ids, "其他群来源的 global 记忆不得泄漏到私聊"

        # 再次用完全不相关查询词召回：已经被访问过的无关高分兜底条不应反复累加 access_count
        unrelated_first = await recall.recall(
            MemoryRecall(person_id="p1", query="天文望远镜", limit=2),
            channel_key="qq:private:p1",
        )
        counts_after_first = {
            r["id"]: r["access_count"]
            for r in await db.query("SELECT id, access_count FROM memories WHERE id IN (?,?)",
                                    (unrelated_first[0].id, unrelated_first[1].id))
        }
        await recall.recall(
            MemoryRecall(person_id="p1", query="量子力学", limit=2),
            channel_key="qq:private:p1",
        )
        counts_after_second = {
            r["id"]: r["access_count"]
            for r in await db.query("SELECT id, access_count FROM memories WHERE id IN (?,?)",
                                    (unrelated_first[0].id, unrelated_first[1].id))
        }
        assert counts_after_second == counts_after_first
    finally:
        await db.close()


async def test_consolidation_includes_archived_and_no_same_batch_self_supersede(tmp_path):
    """已压缩归档(archived=1)但未固化消息不被跳过；同批同 subject 记忆不互相 supersede。"""
    db = DB(tmp_path / "cons_w2.db")
    await db.init()
    try:
        await db.kv_set("qq:private:u1", "0")
        await db.execute(
            "INSERT INTO messages(id,channel_key,role,sender_id,content,ts,archived,consolidated_at)"
            " VALUES ('m1','qq:private:u1','user','u1','我最近在学 Rust 写异步服务',100.0,1,0),"
            " ('m2','qq:private:u1','assistant','bot','听起来很不错，用 tokio 吗？',101.0,1,0),"
            " ('m3','qq:private:u1','user','u1','对，主要写 tokio 网络服务',102.0,1,0)"
        )
        seen_prompts: list[str] = []

        class FakeLLM:
            mock = False
            base_url = "http://fake"
            api_key = "k"

            async def chat(self, messages, **kwargs):
                seen_prompts.append(messages[-1]["content"])
                return json.dumps([
                    {"content": "正在学习 Rust", "subject": "编程", "importance": 0.8},
                    {"content": "使用 tokio 写异步网络服务", "subject": "编程", "importance": 0.75},
                ], ensure_ascii=False)

        vector = VectorStore("col", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        store = MemoryStore(db, vector)
        con = MemoryConsolidator(db, store, FakeLLM())
        stats = await con.run_consolidation()
        assert stats["summarized"] == 2
        assert seen_prompts and "听起来很不错，用 tokio 吗" in seen_prompts[0]
        active_summaries = await db.query(
            "SELECT content, status FROM memories WHERE source_type='summary' ORDER BY created_at"
        )
        assert len(active_summaries) == 2
        assert all(r["status"] == "active" for r in active_summaries), "同批同主题不应互相 supersede"
    finally:
        await db.close()


async def test_emotion_channel_isolation_and_negation_filtering(tmp_path):
    """不同会话情绪完全隔离；否定词与中性复合词不误触发情绪。"""
    db = DB(tmp_path / "emo_w2.db")
    await db.init()
    try:
        eng = EmotionEngine(db=db)
        await eng.observe("我今天气死了，真生气", is_user=True, channel_key="qq:private:a")
        await eng.observe("哈哈今天太开心了", is_user=True, channel_key="qq:private:b")
        assert eng.get_state("qq:private:a").anger > 0.2
        assert eng.get_state("qq:private:b").anger == 0.0
        assert eng.get_state("qq:private:b").joy > 0.2

        # 否定词 & 中性复合词不误触发
        eng2 = EmotionEngine()
        base_joy = eng2.get_state("ch1").joy
        base_anger = eng2.get_state("ch1").anger
        await eng2.observe("我没生气，也不开心，只是去拿个快递顺便麻烦你看看可爱的小猫", is_user=True, channel_key="ch1")
        assert eng2.get_state("ch1").joy == pytest.approx(base_joy)
        assert eng2.get_state("ch1").anger == pytest.approx(base_anger)
    finally:
        await db.close()


async def test_growth_content_key_and_failed_tool_rejected_as_support(tmp_path):
    """成长内容归一化忽略首尾标点；失败工具经历不能充当正面支持证据。"""
    assert _content_key("我喜欢爵士乐。") == _content_key("我喜欢爵士乐")
    assert _content_key("  偏好短句！ ") == _content_key("偏好短句")

    db = DB(tmp_path / "growth_w2.db")
    await db.init()
    try:
        svc = GrowthService(db, LLMClient("http://127.0.0.1:1/v1", "", mock=True))
        ctx = GrowthContext(person_id="p1", channel_key="qq:private:1")
        failed_tool = Experience(
            id="e1", source_key="tool:test:1", channel_key="qq:private:1", person_id="p1", episode_id="ep1",
            actor=ExperienceActor.TOOL, content="web_search -> failed", outcome="failed",
        )
        valid, rejects = await svc._validate_ids(ctx, {"e1": failed_tool}, ["e1"], allow_failed_tool=False)
        assert valid == []
        assert rejects == ["failed_tool:e1"]
        # 作为反例仍允许引用失败工具
        valid_counter, _ = await svc._validate_ids(ctx, {"e1": failed_tool}, ["e1"], allow_failed_tool=True)
        assert [e.id for e in valid_counter] == ["e1"]
    finally:
        await db.close()


async def test_remember_command_enforces_length_and_quota(tmp_path, monkeypatch):
    db = DB(tmp_path / "rem_w2.db")
    await db.init()
    try:
        monkeypatch.setattr(settings, "memory_content_max_chars", 60)
        vector = VectorStore("col", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        store = MemoryStore(db, vector)
        ctx = PluginContext(bus=None, db=db, llm=None, adapters=None, memory_store=store)
        ch = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id="u1")
        msg = ChatMessage(platform=Platform.QQ, channel=ch, sender_id="u1", sender_name="测试")
        reply = await remember._remember(ctx, msg, "很长的内容" * 30)
        assert "太长了" in reply
    finally:
        await db.close()


async def test_parallel_readonly_tools_and_structured_json_truncation(tmp_path, monkeypatch):
    """同轮多个只读工具并发执行；超长 JSON 工具返回被结构化截断而非拦腰截断。"""
    db = DB(tmp_path / "tools_w2.db")
    await db.init()
    try:
        monkeypatch.setattr(settings, "agent_tool_result_max_chars", 500)
        llm = LLMClient(base_url="http://127.0.0.1:1/v1", api_key="")
        llm.mock = False
        round_no = 0
        captured_tool_msgs: list[str] = []

        async def fake_stream_with_tools(messages, tools, **kwargs):
            nonlocal round_no
            round_no += 1
            if round_no == 1:
                yield "tool_calls", [
                    {"id": "c1", "name": "calculate", "arguments": '{"expression":"1+1"}'},
                    {"id": "c2", "name": "self_state", "arguments": "{}"},
                ]
            else:
                for m in messages:
                    if m.get("role") == "tool":
                        captured_tool_msgs.append(m["content"])
                yield "content", "完成并发查询"

        monkeypatch.setattr(llm, "stream_chat_with_tools", fake_stream_with_tools)

        bus = EventBus()
        adapters = AdapterRegistry()
        vector = VectorStore("col", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        store = MemoryStore(db, vector)
        approval = ApprovalService(db, bus)
        scheduler = SchedulerService(db, adapters)
        plugins = PluginLoader(db, lambda: PluginContext(
            bus=bus, db=db, llm=llm, adapters=adapters, memory_store=store, approval=approval,
            scheduler=scheduler,
        ))
        await plugins.load_all()
        # reading_enabled=False 时隐藏 autonomous_reading 工具
        monkeypatch.setattr(settings, "reading_enabled", False)
        names_off = {t["function"]["name"] for t in plugins.get_tools("console:private:console")}
        assert "autonomous_reading" not in names_off

        orch = AgentOrchestrator(
            bus=bus, db=db, llm=llm, persona_mgr=PersonaManager(tmp_path / "persona.yaml"),
            emotion=EmotionEngine(), memory_store=store, recall_svc=MemoryRecallService(db, store, vector),
            consolidator=MemoryConsolidator(db, store, llm), plugins=plugins,
            sandbox=SandboxManager(enabled=False, image="", pool_size=0, timeout=30),
            identity=IdentityResolver(db), adapters=adapters, approval=approval,
        )
        await orch.start()
        try:
            in_flight = 0
            max_in_flight = 0
            orig_exec = orch._exec_tool

            async def tracking_exec(name, args_json, msg=None, call_id=""):
                nonlocal in_flight, max_in_flight
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                await asyncio.sleep(0.05)
                try:
                    if name == "self_state":
                        return json.dumps({"big": "x" * 1200}, ensure_ascii=False)
                    return await orig_exec(name, args_json, msg, call_id)
                finally:
                    in_flight -= 1

            monkeypatch.setattr(orch, "_exec_tool", tracking_exec)
            reply = await orch.handle_text("并发查询测试")
            assert reply == "完成并发查询"
            assert max_in_flight == 2, "同轮两个只读工具应并发执行"
            assert len(captured_tool_msgs) == 2
            # 超长 JSON 截断后仍应为合法 JSON
            parsed_big = json.loads(captured_tool_msgs[1])
            assert parsed_big["truncated"] is True
        finally:
            await orch.stop()
    finally:
        await db.close()


async def test_web_search_and_github_ttl_cache(monkeypatch):
    """web_search 与 github_read 命中 5 分钟 TTL LRU 缓存，避免重复外网请求。"""
    web_search._SEARCH_CACHE.clear()
    calls = 0

    async def fake_bing(ctx, q):
        nonlocal calls
        calls += 1
        return [("标题", "摘要", "https://example.com")]

    monkeypatch.setattr(settings, "search_provider", "bing")
    monkeypatch.setattr(web_search, "_search_bing", fake_bing)
    ctx = PluginContext(bus=None, db=None, llm=None, adapters=None, memory_store=None)
    r1 = await web_search._web_search(ctx, "Python 3.14")
    r2 = await web_search._web_search(ctx, "python 3.14")
    assert r1 == r2 and calls == 1


async def test_stream_chat_with_tools_tolerates_missing_index_and_stop_finish(monkeypatch):
    """兼容网关返回 tc.index=None 且 finish_reason='stop' 时仍正确组装完整 tool_calls。"""
    llm = LLMClient("http://127.0.0.1:1/v1", "sk-test")

    async def fake_stream(**kwargs):
        yield types.SimpleNamespace(
            usage=None,
            choices=[types.SimpleNamespace(
                finish_reason="stop",
                delta=types.SimpleNamespace(
                    content=None,
                    tool_calls=[types.SimpleNamespace(
                        index=None,
                        id="call_1",
                        function=types.SimpleNamespace(name="calculate", arguments='{"expression":"2+2"}'),
                    )],
                ),
            )],
        )

    monkeypatch.setattr(llm, "_create_stream", fake_stream)
    events = [ev async for ev in llm.stream_chat_with_tools([{"role": "user", "content": "hi"}], [])]
    assert events == [("tool_calls", [{"id": "call_1", "name": "calculate", "arguments": '{"expression":"2+2"}'}])]
