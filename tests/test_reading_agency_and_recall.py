"""Tests for autonomous reading agency, topic-driven reflection recall, and split corpus DB."""
from __future__ import annotations

import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from botheart import config
from botheart.agent.reading.autonomous_runner import (
    _LAST_RUN_KEY,
    _select_shortlist,
    run_autonomous_reading,
)
from botheart.agent.reading.service import ReadingService
from botheart.agent.reading.store import ReadingStore
from botheart.core.db import DB
from botheart.plugins.builtin.autonomous_reading import _autonomous_reading


def test_shortlist_balances_in_progress_relevant_and_diverse_works():
    works = [
        SimpleNamespace(id=f"w{i:02d}", title=f"作品{i}", author="作者", kind=f"kind{i % 4}", tags=(f"tag{i}",))
        for i in range(30)
    ]
    works[12] = SimpleNamespace(id="w12", title="孤独与边界", author="甲", kind="novel", tags=("孤独", "边界"))
    positions = {"w01": "2", "w05": "1"}
    chosen = _select_shortlist(works, positions, "最近一直在想关于孤独与边界的问题", limit=8)
    ids = [w.id for w in chosen]
    assert len(ids) == 8
    assert "w01" in ids and "w05" in ids
    assert "w12" in ids


async def test_autonomous_reading_respects_choice_and_does_not_burn_cooldown_on_bad_json(tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, "reading_enabled", True)
    monkeypatch.setattr(config.settings, "reading_autonomous_enabled", True)
    monkeypatch.setattr(config.settings, "data_dir", tmp_path)

    db = DB(tmp_path / "botheart.db")
    await db.init()
    try:
        store = ReadingStore(db)
        await db.execute(
            "INSERT INTO reading_viewpoints(id, work_id, claim, source, created_at) VALUES(?,?,?,?,?)",
            ("vp1", "demo-book", "人只有在自己做出选择时才真正承担后果。", "test", time.time()),
        )
        work = SimpleNamespace(id="demo-book", title="选择的重量", author="测试作者", kind="philosophy", tags=("选择",), text="summary_only")

        answers = [
            "not valid json at all",
            json.dumps({"read": False, "work_id": "", "question": "", "reason": "今天想先安静消化上次读的书"}),
        ]

        class FakeLLM:
            mock = False
            async def chat(self, messages, **kwargs):
                return answers.pop(0)

        service = ReadingService(db, FakeLLM(), catalog={"demo-book": work})
        ctx = SimpleNamespace(
            db=db,
            llm=service.llm,
            msg=None,
            orchestrator=SimpleNamespace(reading=service),
        )

        # 1. Invalid JSON must NOT burn the 24h cooldown
        await run_autonomous_reading(ctx)
        assert await db.kv_get(_LAST_RUN_KEY) is None

        # 2. Genuine choice to skip records her own reason AND sets cooldown
        await run_autonomous_reading(ctx)
        assert await db.kv_get(_LAST_RUN_KEY) is not None
        events = await store.events(limit=10)
        assert any(e["kind"] == "autonomous_skipped" and "安静消化" in e["detail"] for e in events)
    finally:
        await db.close()


async def test_adopted_reflection_topic_recall_and_cache_invalidation(tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, "reading_enabled", True)
    db = DB(tmp_path / "recall.db")
    await db.init()
    try:
        store = ReadingStore(db)
        r1 = await store.create_reflection(topic="局外人", question="怎么看局外人的诚实？", context="ctx")
        r1 = await store.save_reflection_answer(r1["id"], answer="我更看重不伪装自己的感受，即使不被理解也不拿大词装感动。", answer_kind="answer", model="m")
        await store.decide_reflection(r1["id"], decision="adopt", reason="好", expected_revision=r1["revision"])

        r2 = await store.create_reflection(topic="道德经", question="怎么看无为？", context="ctx")
        r2 = await store.save_reflection_answer(r2["id"], answer="能行动时拿无为当借口只是逃避，只有尽力之后才谈顺势。", answer_kind="answer", model="m")
        await store.decide_reflection(r2["id"], decision="reject", reason="不采纳", expected_revision=r2["revision"])

        svc = ReadingService(db, None, catalog={})
        # Short greeting -> empty (no pollution)
        assert await svc.recall_reflections("早安") == ""
        assert await svc.recall_reflections("今天中午吃什么呀") == ""

        # Topic hit -> recalls adopted reflection only
        hit = await svc.recall_reflections("我最近在想《局外人》里那种不伪装自己感受的态度")
        assert "局外人" in hit and "不伪装自己" in hit
        assert "道德经" not in hit

        # Rejected reflection is excluded
        assert await svc.recall_reflections("你怎么看道德经里的无为思想") == ""

        # Adopting a new reflection invalidates cache automatically
        r3 = await store.create_reflection(topic="三体", question="文明与生存", context="ctx")
        r3 = await store.save_reflection_answer(r3["id"], answer="生存压力不能自动豁免对具体个人的伤害。", answer_kind="answer", model="m")
        await store.decide_reflection(r3["id"], decision="adopt", reason="好", expected_revision=r3["revision"])
        hit2 = await svc.recall_reflections("聊聊三体里文明生存和具体个人的关系")
        assert "三体" in hit2 and "具体个人" in hit2

        # autonomous_reading tool action="reflections" works read-only
        ctx = SimpleNamespace(msg=None, orchestrator=SimpleNamespace(reading=svc))
        tool_out = json.loads(await _autonomous_reading(ctx, action="reflections", question="局外人"))
        assert len(tool_out["reflections"]) >= 1
        assert tool_out["reflections"][0]["topic"] == "局外人"
    finally:
        await db.close()


async def test_split_reading_corpus_attach_and_event_pruning(tmp_path):
    main_db_path = tmp_path / "botheart.db"
    corpus_path = tmp_path / "reading_corpus.sqlite3"

    # Build a split corpus DB with reading_viewpoints
    with sqlite3.connect(corpus_path) as c:
        c.execute(
            "CREATE TABLE reading_viewpoints ("
            "id TEXT PRIMARY KEY, work_id TEXT NOT NULL, claim TEXT NOT NULL,"
            "source TEXT NOT NULL, speaker TEXT DEFAULT '', context TEXT DEFAULT '', created_at REAL NOT NULL)"
        )
        c.execute(
            "INSERT INTO reading_viewpoints VALUES('v1','book-x','独立思考很珍贵','s','','',1.0)"
        )
        c.commit()

    # Initialize main DB, drop reading_viewpoints from main so queries resolve to attached reading_corpus
    db = DB(main_db_path)
    await db.init()
    await db.close()
    with sqlite3.connect(main_db_path) as m:
        m.execute("DROP TABLE reading_viewpoints")
        m.commit()

    db2 = DB(main_db_path)
    await db2.init()
    try:
        store = ReadingStore(db2)
        works = await store.works_with_viewpoints()
        assert works == {"book-x"}
        vps = await store.list_viewpoints("book-x")
        assert len(vps) == 1 and vps[0]["claim"] == "独立思考很珍贵"
        # Works inside transaction() connection too
        async with db2.transaction():
            assert await store.works_with_viewpoints() == {"book-x"}

        # Event pruning trims old failed noise while preserving autonomous events
        for i in range(60):
            await store.add_event(kind="failed", detail=f"err-{i}")
        await store.add_event(kind="autonomous_reflection", work_id="book-x", detail="心读了一段")
        pruned = await store.prune_failed_events(keep_failed=50)
        assert pruned == 10
        remaining = await store.events(limit=100)
        assert any(e["kind"] == "autonomous_reflection" for e in remaining)
    finally:
        await db2.close()
