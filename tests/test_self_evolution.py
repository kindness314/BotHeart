"""Tests for SelfEvolution ledger, first-person felt_context, API endpoints, and anti-AI voice anchor."""
from __future__ import annotations

import time
import uuid

import httpx
import pytest
from fastapi import FastAPI

from botheart.agent.evolution import SelfEvolution
from botheart.agent.prompts import NATURAL_VOICE_ANCHOR, SYSTEM_PROMPT_TEMPLATE
from botheart.core.db import DB
from botheart.web.api import WebDeps, create_api_router


def test_prompts_ban_robotic_patterns_and_colon_lead():
    assert "先用一句话给结论" not in SYSTEM_PROMPT_TEMPLATE
    assert "总分冒号开头" in NATURAL_VOICE_ANCHOR
    assert "免责转折三明治" in NATURAL_VOICE_ANCHOR
    assert "例行收尾" in NATURAL_VOICE_ANCHOR


@pytest.mark.asyncio
async def test_evolution_fluency_trend_and_felt_context(tmp_path):
    db = DB(str(tmp_path / "botheart.db"))
    await db.init()
    try:
        evo = SelfEvolution(db)
        now = time.time()

        # Empty state -> quiet & empty felt_context (never fabricates feelings)
        summary0 = await evo.status_summary()
        assert summary0["fluency"]["trend"] == "quiet"
        assert await evo.felt_context() == ""

        # Seed previous-week failures (3 failed, 1 succeeded) + last-24h clean successes (4 succeeded, 0 failed)
        async def _exp(outcome: str, ts: float):
            await db.execute(
                "INSERT INTO experiences(id, episode_id, source_key, channel_key, actor, content, outcome, occurred_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, "ep1", f"src:{uuid.uuid4().hex}", "qqbot:private:u1", "tool", "t", outcome, ts),
            )

        for i in range(3):
            await _exp("failed", now - 3 * 86400 + i)
        await _exp("succeeded", now - 3 * 86400 + 10)
        for i in range(4):
            await _exp("succeeded", now - 3600 + i)

        snap = await evo.record_snapshot({"reading": True})
        assert snap is not None
        # Second non-forced call within 6h is throttled
        assert await evo.record_snapshot({"reading": True}) is None

        # Add milestone + verify 7d dedup
        m1 = await evo.add_milestone("现在读书能自己挑想看的书，读完也能顺嘴聊起读后感", category="reading")
        m2 = await evo.add_milestone("现在读书能自己挑想看的书，读完也能顺嘴聊起读后感", category="reading")
        assert m1["id"] == m2["id"]

        summary = await evo.status_summary()
        assert summary["fluency"]["trend"] == "smoother"
        assert summary["fluency"]["ok_24h"] == 4
        assert summary["fluency"]["fail_24h"] == 0

        felt = await evo.felt_context()
        assert "顺手了不少" in felt
        assert "现在读书能自己挑想看的书" in felt
        assert "workbench" not in felt
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_evolution_api_endpoints(tmp_path, monkeypatch):
    from botheart.config import settings

    monkeypatch.setattr(settings, "admin_token", "evo-tok")
    db = DB(str(tmp_path / "botheart.db"))
    await db.init()
    try:
        app = FastAPI()
        app.include_router(create_api_router(WebDeps(db=db, llm=None)))
        headers = {"Authorization": "Bearer evo-tok"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r_post = await client.post(
                "/api/evolution/milestones",
                headers=headers,
                json={"summary": "私聊连发几句能合并听懂，不再自己重复回两遍", "category": "upgrade"},
            )
            assert r_post.status_code == 200
            r_get = await client.get("/api/evolution", headers=headers)
            assert r_get.status_code == 200
            body = r_get.json()
            assert "私聊连发几句能合并听懂，不再自己重复回两遍" in body["recent_milestones"]
            assert "近期自己真实变好的地方" in body["felt"]
    finally:
        await db.close()
