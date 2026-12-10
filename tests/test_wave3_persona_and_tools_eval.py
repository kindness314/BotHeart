"""Wave 3 评测：多轮人格演化、隐性情绪理解、工具权限收敛与参数自愈。"""
from __future__ import annotations

import json
import time
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from botheart.agent.emotion import EmotionEngine
from botheart.agent.growth import (
    GrowthContext,
    GrowthService,
    KIND_TRAIT,
    STATUS_ACTIVE,
    _content_key,
)
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.persona import PersonaManager
from botheart.adapters.base import AdapterRegistry
from botheart.config import settings
from botheart.core.approval import ApprovalService
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.core.scheduler import SchedulerService
from botheart.core.tool_policy import parse_tool_arguments, repair_tool_arguments
from botheart.identity.resolver import IdentityResolver
from botheart.memory.consolidate import MemoryConsolidator
from botheart.memory.recall import MemoryRecallService
from botheart.memory.store import MemoryStore
from botheart.memory.vector import VectorStore
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.plugins.loader import PluginLoader
from botheart.sandbox.manager import SandboxManager


async def _seed_active_trait(
    db: DB,
    *,
    channel_key: str,
    person_id: str,
    item_id: str,
    content: str,
    condition: str = "",
    updated_at: float,
    exp_id: str,
) -> None:
    await db.execute(
        "INSERT INTO experiences(id, source_key, channel_key, person_id, episode_id, actor, content, occurred_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (exp_id, f"msg:{exp_id}", channel_key, person_id, f"ep-{exp_id}", "user", f"支持经历：{content}", updated_at),
    )
    await db.execute(
        "INSERT INTO growth_items("
        "id, person_id, channel_key, content, content_key, subject, scope, kind, status, condition, revision, fingerprint, created_at, updated_at"
        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            item_id,
            person_id,
            channel_key,
            content,
            _content_key(content),
            "other",
            "relation",
            KIND_TRAIT,
            STATUS_ACTIVE,
            condition,
            2,
            f"fp-{item_id}",
            updated_at - 10,
            updated_at,
        ),
    )
    await db.execute(
        "INSERT INTO growth_evidence(item_id, experience_id, role, added_at) VALUES(?,?,?,?)",
        (item_id, exp_id, "support", updated_at),
    )


@pytest.mark.asyncio
async def test_growth_select_topic_aware_ranking_and_kv_stability(tmp_path: Path):
    """active trait 超过上限时按当前话题相关性优先挑选；不超过上限时保持更新时间序稳定。"""
    db = DB(tmp_path / "growth_topic.db")
    await db.init()
    try:
        svc = GrowthService(db, llm=None)
        ctx = GrowthContext(channel_key="qq:private:u1", person_id="p1")
        now = time.time()
        # 写入 4 条 active trait，最旧的一条关于摄影与胶片相机
        await _seed_active_trait(
            db, channel_key=ctx.channel_key, person_id=ctx.person_id,
            item_id="t_photo", content="对方热爱胶片相机和街头摄影，聊镜头参数时会特别展开",
            condition="聊摄影器材时", updated_at=now - 400, exp_id="e_photo",
        )
        await _seed_active_trait(
            db, channel_key=ctx.channel_key, person_id=ctx.person_id,
            item_id="t_coffee", content="对方早上习惯喝手冲浅烘咖啡，不太喜欢太甜的饮品",
            updated_at=now - 300, exp_id="e_coffee",
        )
        await _seed_active_trait(
            db, channel_key=ctx.channel_key, person_id=ctx.person_id,
            item_id="t_code", content="对方写 Rust 和 Python 时偏爱先看最小可复现示例",
            updated_at=now - 200, exp_id="e_code",
        )
        await _seed_active_trait(
            db, channel_key=ctx.channel_key, person_id=ctx.person_id,
            item_id="t_sleep", content="对方加班后容易晚睡，深夜聊天更喜欢简短温和的陪伴",
            updated_at=now - 100, exp_id="e_sleep",
        )

        # limit=2 且有 4 条候选：问胶片相机时，即使 t_photo 最旧也应排第一
        picked = await svc.select(ctx, limit=2, query_text="我刚收了一台胶片相机，准备周末去扫街摄影")
        assert [it.id for it in picked][0] == "t_photo"
        assert len(picked) == 2

        # limit=6 且只有 4 条候选：全部装得下，保持按 updated_at 倒序不变（保护 KV Prefix Cache）
        all_items = await svc.select(ctx, limit=6, query_text="胶片相机摄影")
        assert [it.id for it in all_items] == ["t_sleep", "t_code", "t_coffee", "t_photo"]

        text, provenance = await svc.select_context_with_provenance(ctx, limit=2, query_text="胶片相机摄影")
        assert "胶片相机" in text
        assert provenance[0].id == "t_photo"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_growth_blocks_self_excited_echo_but_allows_substantive_evidence(tmp_path: Path):
    """刚注入的 trait 若只得到短期简短附和，反思阶段必须拒绝为 self_excited_echo；实质新经历允许通过。"""
    db = DB(tmp_path / "growth_echo.db")
    await db.init()
    try:
        class _DummyLLM:
            provider = "mock"
            model = "mock-think"
            async def chat(self, messages, **kwargs):
                return json.dumps([
                    {
                        "content": "对方聊到加班时偏好简短安慰",
                        "subject": "other",
                        "scope": "relation",
                        "evidence_ids": [self.target_eid],
                        "counterevidence_ids": [],
                    }
                ], ensure_ascii=False)

        llm = _DummyLLM()
        svc = GrowthService(db, llm=llm)
        ctx = GrowthContext(channel_key="qq:private:u2", person_id="p2")
        now = time.time()
        await _seed_active_trait(
            db, channel_key=ctx.channel_key, person_id=ctx.person_id,
            item_id="t_base", content="对方聊到加班时偏好简短安慰",
            updated_at=now - 120, exp_id="e_base",
        )
        active = await svc.select(ctx, limit=6)
        svc.record_injected(ctx, active, now=now)

        # 注入 30 秒后用户只发了一句简短附和“嗯嗯确实”
        await db.execute(
            "INSERT INTO experiences(id, source_key, channel_key, person_id, episode_id, actor, content, occurred_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            ("e_echo", "msg:e_echo", ctx.channel_key, ctx.person_id, "ep-echo", "user", "嗯嗯，确实！", now + 30),
        )
        llm.target_eid = "e_echo"
        items_echo = await svc.reflect(ctx, ["ep-echo"])
        assert items_echo == []
        run = await db.query_one("SELECT reason FROM growth_reflections ORDER BY created_at DESC LIMIT 1")
        assert run and "self_excited_echo" in run["reason"]

        # 若用户给出具体详尽的新背景，则属于独立实质经历，允许记录支持
        await db.execute(
            "INSERT INTO experiences(id, source_key, channel_key, person_id, episode_id, actor, content, occurred_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (
                "e_real",
                "msg:e_real",
                ctx.channel_key,
                ctx.person_id,
                "ep-real",
                "user",
                "今天又连续改了六小时线上故障刚下班，太累了不想听长篇分析，陪我说两句轻松的就行",
                now + 60,
            ),
        )
        llm.target_eid = "e_real"
        items_real = await svc.reflect(ctx, ["ep-real"])
        assert len(items_real) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_growth_reconcile_merged_episodes(tmp_path: Path):
    db = DB(tmp_path / "growth_merge.db")
    await db.init()
    try:
        svc = GrowthService(db, llm=None)
        now = time.time()
        await db.execute(
            "INSERT INTO experiences(id, source_key, channel_key, person_id, episode_id, actor, content, occurred_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            ("e1", "msg:e1", "qq:private:u3", "p3", "ep-old", "user", "测试内容", now),
        )
        changed = await svc.reconcile_merged_episodes("qq:private:u3", "ep-keep", "ep-old")
        assert changed == 1
        row = await db.query_one("SELECT episode_id FROM experiences WHERE id='e1'")
        assert row["episode_id"] == "ep-keep"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_emotion_implicit_distress_and_sarcasm():
    """隐性低落/疲惫、省略号低能量、以及“呵呵/行吧”等反讽不误判为开心。"""
    eng = EmotionEngine()
    base_v = eng.get_state("ch:distress").valence
    await eng.observe("算了，好累，不想说了", is_user=True, channel_key="ch:distress")
    st_distress = eng.get_state("ch:distress")
    assert st_distress.valence < base_v
    assert st_distress.sadness > 0.0

    # 反讽叠加正面词（“呵呵太棒了”）绝不抬升 joy 或 valence
    base_sarc_v = eng.get_state("ch:sarc").valence
    base_sarc_joy = eng.get_state("ch:sarc").joy
    await eng.observe("呵呵，真是太棒了，行吧随便你", is_user=True, channel_key="ch:sarc")
    st_sarc = eng.get_state("ch:sarc")
    assert st_sarc.valence < base_sarc_v
    assert st_sarc.joy <= base_sarc_joy

    # 简短省略号低能量
    base_ell_v = eng.get_state("ch:ell").valence
    await eng.observe("唉……", is_user=True, channel_key="ch:ell")
    st_ell = eng.get_state("ch:ell")
    assert st_ell.valence < base_ell_v
    assert st_ell.sadness > 0.0


def test_repair_tool_arguments_recovers_common_llm_glitches():
    assert parse_tool_arguments(repair_tool_arguments("")) == {}
    assert parse_tool_arguments(repair_tool_arguments("   ")) == {}
    assert parse_tool_arguments(repair_tool_arguments("```json\n{\"a\": 1,}\n```")) == {"a": 1}
    assert parse_tool_arguments(repair_tool_arguments("{\"items\": [1, 2,], \"ok\": true,}")) == {
        "items": [1, 2],
        "ok": True,
    }
    # 真正破坏的 JSON 保持原样交由上层报 invalid_arguments
    broken = "{not valid json"
    assert repair_tool_arguments(broken) == broken


@pytest.mark.asyncio
async def test_plugin_loader_hides_owner_only_tools_for_non_owner(tmp_path: Path):
    db = DB(tmp_path / "loader_owner.db")
    await db.init()
    try:
        loader = PluginLoader(db, ctx_builder=lambda: None)
        p_agenda = BotPlugin("agenda", description="owner agenda")
        p_agenda.tool("agenda", description="agenda", parameters={"type": "object", "properties": {}})(AsyncMock())
        p_watch = BotPlugin("github_watch", description="watch")
        p_watch.tool("github_monitor_status", description="watch", parameters={"type": "object", "properties": {}})(AsyncMock())
        p_calc = BotPlugin("calc", description="calc")
        p_calc.tool("calculate", description="calc", parameters={"type": "object", "properties": {}})(AsyncMock())
        for p in (p_agenda, p_watch, p_calc):
            loader._plugins[p.name] = p
            loader._enabled[p.name] = True

        non_owner_names = {t["function"]["name"] for t in loader.get_tools("qq:group:123", is_owner=False)}
        owner_names = {t["function"]["name"] for t in loader.get_tools("qq:private:owner", is_owner=True)}
        assert "calculate" in non_owner_names
        assert "agenda" not in non_owner_names
        assert "github_monitor_status" not in non_owner_names
        assert {"calculate", "agenda", "github_monitor_status"} <= owner_names
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_llm_stream_marks_unrepairable_args_instead_of_crashing():
    """stream_chat_with_tools 对可修复参数直接修复，对不可修复参数打标 invalid_arguments 交给编排器自愈。"""
    client = LLMClient.__new__(LLMClient)
    client.mock = False
    client._client = object()
    client._record_usage = lambda *a, **k: None
    client._record_success = lambda *a, **k: None
    client._record_error = lambda *a, **k: None
    client._session_headers = lambda *a, **k: {}

    async def _fake_stream(*args, **kwargs):
        chunks = [
            types.SimpleNamespace(
                usage=None,
                choices=[types.SimpleNamespace(
                    finish_reason=None,
                    delta=types.SimpleNamespace(
                        content=None,
                        tool_calls=[
                            types.SimpleNamespace(
                                index=0,
                                id="call_1",
                                function=types.SimpleNamespace(name="calculate", arguments="```json\n{\"expr\": \"1+1\",}\n```"),
                            ),
                            types.SimpleNamespace(
                                index=1,
                                id="call_2",
                                function=types.SimpleNamespace(name="calculate", arguments="{bad json"),
                            ),
                        ],
                    ),
                )],
            ),
            types.SimpleNamespace(
                usage=None,
                choices=[types.SimpleNamespace(
                    finish_reason="tool_calls",
                    delta=types.SimpleNamespace(content=None, tool_calls=None),
                )],
            ),
        ]
        for c in chunks:
            yield c

    client._create_stream = _fake_stream
    events = [ev async for ev in client.stream_chat_with_tools([{"role": "user", "content": "hi"}], tools=[])]
    assert len(events) == 1
    kind, calls = events[0]
    assert kind == "tool_calls"
    assert calls[0]["arguments"] == '{"expr": "1+1"}'
    assert "invalid_arguments" not in calls[0]
    assert calls[1]["name"] == "calculate"
    assert calls[1].get("invalid_arguments")


@pytest.mark.asyncio
async def test_orchestrator_self_corrects_malformed_tool_json_in_single_turn(tmp_path: Path, monkeypatch):
    """模型第 1 轮输出损坏 JSON 时编排器回传 tool error，模型第 2 轮修正参数并在同轮内完成回复。"""
    db = DB(tmp_path / "orch_self_heal.db")
    await db.init()
    try:
        llm = LLMClient("http://127.0.0.1:1/v1", "sk-test")
        rounds = 0
        seen_error_feedback = False

        async def fake_stream_with_tools(messages, tools=None, **kwargs):
            nonlocal rounds, seen_error_feedback
            rounds += 1
            if rounds == 1:
                yield "tool_calls", [
                    {"id": "c_bad", "name": "calculate", "arguments": "{broken", "invalid_arguments": "Expecting property name"},
                ]
            elif rounds == 2:
                tool_msgs = [m["content"] for m in messages if m.get("role") == "tool"]
                seen_error_feedback = any("JSON 格式无效" in c for c in tool_msgs)
                yield "tool_calls", [
                    {"id": "c_ok", "name": "calculate", "arguments": '{"expression":"6*7"}'},
                ]
            else:
                yield "content", "算出来了，是 42。"

        monkeypatch.setattr(llm, "stream_chat_with_tools", fake_stream_with_tools)
        monkeypatch.setattr(settings, "communication_feedback_enabled", False)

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
        orch = AgentOrchestrator(
            bus=bus, db=db, llm=llm, persona_mgr=PersonaManager(tmp_path / "persona.yaml"),
            emotion=EmotionEngine(), memory_store=store, recall_svc=MemoryRecallService(db, store, vector),
            consolidator=MemoryConsolidator(db, store, llm), plugins=plugins,
            sandbox=SandboxManager(enabled=False, image="", pool_size=0, timeout=30),
            identity=IdentityResolver(db), adapters=adapters, approval=approval,
        )
        await orch.start()
        try:
            reply = await orch.handle_text("帮我算 6 乘 7")
            assert reply == "算出来了，是 42。"
            assert seen_error_feedback is True
            assert rounds == 3
        finally:
            await orch.stop()
    finally:
        await db.close()
