"""回归测试：时间感五处修复（clock / 当前时间块 / 召回记忆时间 / 历史相对时间 / 记忆固化与压缩可读时间）与 SQLite 写锁防冲突。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from botheart.adapters.base import AdapterRegistry
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.persona import PersonaManager
from botheart.agent.emotion import EmotionEngine
from botheart.core import clock
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.identity.resolver import IdentityResolver
from botheart.memory import MemoryConsolidator, MemoryRecallService, MemoryStore, VectorStore
from botheart.plugins.base import PluginContext
from botheart.plugins.loader import PluginLoader
from botheart.sandbox import SandboxManager
from botheart.schemas.memory import MemoryEntry, MemoryKind
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform


def test_clock_format_current_time_block_and_relative_helpers():
    tz = clock.local_tz()
    # 2026-12-12 是星期六，00:54 属于凌晨
    now_dt = datetime(2026, 12, 12, 0, 54, tzinfo=tz)
    yesterday_ts = datetime(2026, 12, 11, 23, 30, tzinfo=tz).timestamp()
    same_day_ts = datetime(2026, 12, 12, 0, 42, tzinfo=tz).timestamp()
    ten_days_ago_ts = (now_dt - timedelta(days=10)).timestamp()

    block_cross = clock.format_current_time_block(now_dt, last_msg_ts=yesterday_ts)
    assert "2026-12-12T00:54+08:00 星期六（凌晨）" in block_cross
    assert "昨天=2026-12-11（星期五）" in block_cross
    assert "今天=2026-12-12（星期六）" in block_cross
    assert "明天=2026-12-13（星期日）" in block_cross
    assert "已跨天" in block_cross
    assert "昨天 23:30" in block_cross

    block_same = clock.format_current_time_block(now_dt, last_msg_ts=same_day_ts)
    assert "12 分钟（同一天）" in block_same

    assert "今天·12分钟前" in clock.format_history_time_cn(same_day_ts, now_dt)
    assert "周五·昨天" in clock.format_history_time_cn(yesterday_ts, now_dt)
    assert "10天前" in clock.format_memory_time_cn(ten_days_ago_ts, now_dt)


@pytest.mark.asyncio
async def test_orchestrator_prompt_includes_weekday_memory_recorded_at_and_readable_compaction(tmp_path):
    db = DB(tmp_path / "time.db")
    await db.init()
    try:
        bus = EventBus()
        captured: list[list[dict]] = []

        class _CaptureLLM(LLMClient):
            def __init__(self):
                super().__init__("http://stub/v1", "sk-stub", mock=False)

            async def stream_chat(self, messages, **kwargs):
                captured.append(messages)
                yield "明白啦"

            async def stream_chat_with_tools(self, messages, tools=None, **kwargs):
                captured.append(messages)
                yield ("content", "明白啦")

        llm = _CaptureLLM()
        vector = VectorStore("test_col", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        mem_store = MemoryStore(db, vector)
        recall = MemoryRecallService(db, mem_store, vector)
        persona = PersonaManager(tmp_path / "persona.json")
        emotion = EmotionEngine(db=db)
        identity = IdentityResolver(db)
        plugins = PluginLoader(db, lambda: PluginContext(bus, db, llm, None, mem_store))
        orch = AgentOrchestrator(
            bus=bus,
            db=db,
            llm=llm,
            persona_mgr=persona,
            emotion=emotion,
            memory_store=mem_store,
            recall_svc=recall,
            consolidator=None,
            plugins=plugins,
            sandbox=SandboxManager(enabled=False, image="", pool_size=0, timeout=30),
            identity=identity,
            adapters=AdapterRegistry(),
            approval=None,
        )
        await orch.start()

        ch = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="u1")
        person = await identity.resolve(Platform.QQBOT, "u1", "测试")
        old_ts = clock.now_local().timestamp() - 8 * 86400
        await mem_store.add(
            MemoryEntry(
                person_id=person.id,
                kind=MemoryKind.EPISODIC,
                content="准备实验报告",
                created_at=old_ts,
                source_channel=ch.key(),
            )
        )
        # 插入一条昨天的历史消息
        yest_ts = clock.now_local().timestamp() - 25 * 3600
        await db.execute(
            "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, ts) VALUES(?,?,?,?,?,?,?)",
            ("m-old", ch.key(), "user", "昨天聊了实验报告", "u1", "测试", yest_ts),
        )

        msg = ChatMessage(
            platform=Platform.QQBOT,
            channel=ch,
            sender_id="u1",
            sender_name="测试",
            raw_text="实验报告现在怎么样了",
        )
        await orch._generate_reply(msg, person)
        assert captured
        sys_text = "\n".join(m["content"] for m in captured[-1] if m["role"] == "system")
        assert "日历锚点：昨天=" in sys_text
        assert "星期" in sys_text
        assert "recorded_at" in sys_text
        assert "8天前" in sys_text
        assert "已跨天" in sys_text

        # 验证 _compaction_prefix 输出人类可读时间而非裸 Unix 浮点
        rows = [
            {
                "id": "m-old",
                "role": "user",
                "content": "测试压缩",
                "ts": yest_ts,
                "sender_id": "u1",
                "sender_name": "测试",
                "platform_msg_id": "",
                "segments_json": "[]",
                "attempted": 0,
            }
        ]
        _, compact_prompt, _ = orch._compaction_prefix(ch.key(), rows, None, retry=False)
        assert clock.format_readable_ts(yest_ts) in compact_prompt
        assert f'"ts":{yest_ts}' not in compact_prompt
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_consolidator_includes_readable_dates_in_summary_prompt(tmp_path):
    db = DB(tmp_path / "cons.db")
    await db.init()
    try:
        prompts: list[str] = []

        class _StubLLM(LLMClient):
            def __init__(self):
                super().__init__("http://stub/v1", "sk-stub", mock=False)

            async def chat(self, messages, **kwargs):
                prompts.append(messages[-1]["content"])
                return "[]"

        llm = _StubLLM()
        vector = VectorStore("test_col", "http://127.0.0.1:1", embed_fn=lambda texts: None)
        store = MemoryStore(db, vector)
        cons = MemoryConsolidator(db, store, llm)
        ts = datetime(2026, 12, 10, 14, 30, tzinfo=clock.local_tz()).timestamp()
        msgs = [{"id": "m1", "role": "user", "content": "明天下午要考四级", "ts": ts}]
        await cons._summarize_channel("qqbot:private:u1", msgs, "p1")
        assert prompts
        assert "2026-12-10 14:30 周四" in prompts[0]
        assert "换算为具体日期" in prompts[0]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_db_concurrent_kv_writes_and_locked_retry(tmp_path):
    db = DB(tmp_path / "lock.db")
    await db.init()
    try:
        # 1. 高并发 kv_set 经 _write_lock 串行，零 database is locked
        await asyncio.gather(*(db.kv_set(f"k:{i}", f"v:{i}") for i in range(40)))
        assert await db.kv_get("k:39") == "v:39"

        # 2. 模拟瞬时 database is locked，应自动重试成功
        calls = {"n": 0}
        real_execute = db.conn.execute

        async def _flaky_execute(sql, params=()):
            if "k:flaky" in str(params) and calls["n"] < 2:
                calls["n"] += 1
                raise sqlite3.OperationalError("database is locked")
            return await real_execute(sql, params)

        db.conn.execute = _flaky_execute  # type: ignore[method-assign]
        try:
            await db.kv_set("k:flaky", "ok")
        finally:
            db.conn.execute = real_execute  # type: ignore[method-assign]
        assert calls["n"] == 2
        assert await db.kv_get("k:flaky") == "ok"
    finally:
        await db.close()
