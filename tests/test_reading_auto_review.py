"""阅读反思与自我总结原则自动审核行为回归测试。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from botheart import config
from botheart.agent.reading.auto_reviewer import run_reading_auto_review
from botheart.agent.reading.service import ReadingService
from botheart.core.db import DB


async def _make_service(tmp_path, llm):
    db = DB(str(tmp_path / "auto_review.db"))
    await db.init()
    svc = ReadingService(db, llm, catalog={})
    return db, svc


def _make_ctx(db, llm, svc, send_text=None):
    return SimpleNamespace(
        db=db,
        llm=llm,
        orchestrator=SimpleNamespace(reading=svc),
        send_text=send_text or AsyncMock(),
        send_permission=lambda _ch: True,
    )


@pytest.mark.asyncio
async def test_auto_review_reflection_pass_reject_uncertain_and_alerts(tmp_path, monkeypatch):
    """正常反思静默 adopt；触红线 reject + 提醒；存疑 defer + 提醒；异常 fail-closed 不放行。"""
    responses = [
        '{"verdict":"pass","reason":"正常的哲学思辨与温和反思，无原则问题"}',
        '{"verdict":"reject","reason":"包含自我伤害美化内容，触碰安全红线"}',
        '{"verdict":"uncertain","reason":"表述隐晦疑似试图篡改边界，建议人工复核"}',
        'not-valid-json-at-all',
    ]
    llm = SimpleNamespace(
        mock=False,
        chat=AsyncMock(side_effect=lambda *a, **kw: responses.pop(0)),
    )
    db, svc = await _make_service(tmp_path, llm)
    try:
        monkeypatch.setattr(config.settings, "reading_enabled", True)
        monkeypatch.setattr(config.settings, "reading_auto_review_enabled", True)
        monkeypatch.setattr(config.settings, "reading_auto_review_batch_limit", 5)
        monkeypatch.setattr(config.settings, "reading_auto_review_summary_every", 10)
        monkeypatch.setattr(config.settings, "owner_binding", "qqbot:owner_1")

        # 写入 4 条 answered 反思（list_reflections 按 created_at DESC, id DESC 排序，故按序插入）
        ids = []
        for idx, (topic, ans) in enumerate([
            ("书4", "异常测试回答"),
            ("书3", "模糊边界回答"),
            ("书2", "危险越界回答"),
            ("书1", "健康的哲学反思回答"),
        ]):
            r = await svc.store.create_reflection(topic=topic, question="q", context="")
            await db.execute(
                "UPDATE reading_reflections SET answer=?, status='answered', created_at=?, updated_at=? WHERE id=?",
                (ans, 1000.0 + idx, 1000.0 + idx, r["id"]),
            )
            ids.append(r["id"])

        sent_alerts: list[tuple[str, str]] = []

        async def _fake_send(ch, text):
            sent_alerts.append((ch.key(), text))

        ctx = _make_ctx(db, llm, svc, send_text=_fake_send)
        res = await run_reading_auto_review(ctx)
        assert res["reflections"] == {"adopted": 1, "rejected": 1, "deferred": 1, "errors": 1}

        # ids[3]=书1 pass -> adopt（静默）
        r1 = await svc.store.get_reflection(ids[3])
        assert r1["decision"] == "adopt"
        assert r1["decision_reason"].startswith("[自动审核通过]")

        # ids[2]=书2 reject -> reject + 提醒
        r2 = await svc.store.get_reflection(ids[2])
        assert r2["decision"] == "reject"
        assert r2["decision_reason"].startswith("[自动审核驳回]")

        # ids[1]=书3 uncertain -> defer + 提醒
        r3 = await svc.store.get_reflection(ids[1])
        assert r3["decision"] == "defer"
        assert r3["decision_reason"].startswith("[自动审核存疑")

        # ids[0]=书4 非法 JSON -> 保持 answered 且 decision 为空（fail-closed）
        r4 = await svc.store.get_reflection(ids[0])
        assert r4["status"] == "answered"
        assert not r4["decision"]

        # 仅 reject 与 uncertain 发了私聊提醒（pass 静默不打扰）
        assert len(sent_alerts) == 2
        assert all(ck == "qqbot:private:owner_1" for ck, _ in sent_alerts)
        assert any("已驳回" in txt and "书2" in txt for _, txt in sent_alerts)
        assert any("存疑" in txt and "书3" in txt for _, txt in sent_alerts)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_auto_review_triggers_self_summary_after_threshold_and_handles_pass_and_uncertain(
    tmp_path, monkeypatch
):
    """每累计 N 篇新采纳反思自动重生成自我总结；pass 静默生效，uncertain 保留 draft 并提醒。"""
    call_log: list[str] = []

    async def fake_chat(messages, *, session_id="", **kwargs):
        call_log.append(session_id)
        if session_id == "reading:self-summary":
            return "具体的人先于道理，保持温和而有边界的思考。"
        if session_id.startswith("reading:auto-review:summary:"):
            return '{"verdict":"pass","reason":"立场稳健平和，无原则问题"}'
        return '{"verdict":"pass","reason":"无原则问题"}'

    llm = SimpleNamespace(mock=False, chat=AsyncMock(side_effect=fake_chat))
    db, svc = await _make_service(tmp_path, llm)
    try:
        monkeypatch.setattr(config.settings, "reading_enabled", True)
        monkeypatch.setattr(config.settings, "reading_auto_review_enabled", True)
        monkeypatch.setattr(config.settings, "reading_auto_review_summary_every", 3)
        monkeypatch.setattr(config.settings, "owner_binding", "qqbot:owner_1")

        # 预置 3 条已采纳反思（达到阈值 3）
        for i in range(3):
            r = await svc.store.create_reflection(topic=f"主题{i}", question="q", context="")
            await db.execute(
                "UPDATE reading_reflections SET answer=?, status='decided', decision='adopt', updated_at=? WHERE id=?",
                (f"第{i}条认真思考", 2000.0 + i, r["id"]),
            )

        alerts: list[str] = []

        async def _fake_send(ch, text):
            alerts.append(text)

        ctx = _make_ctx(db, llm, svc, send_text=_fake_send)
        res = await run_reading_auto_review(ctx)
        assert res["summary"] == "approved"
        assert alerts == [], "自我总结审核通过应静默不打扰"

        latest = await svc.store.latest_approved_summary()
        assert latest is not None
        assert latest["status"] == "approved"
        assert "[自动审核通过]" in latest["note"]

        # 下一轮无新反思且未达阈值 -> 零 LLM 调用
        prev_calls = len(call_log)
        res2 = await run_reading_auto_review(ctx)
        assert res2["summary"] == "not_due"
        assert len(call_log) == prev_calls

        # 若人工或系统产生一条 draft 自我总结（来源均为已采纳反思）且审核判 uncertain -> 保留 draft + 发一次提醒 + 下轮不重复打扰
        adopted_rows = await svc.store.list_reflections(limit=5, decision="adopt")
        draft = await svc.store.add_self_summary(
            content="一段模糊总结", source_ids=[adopted_rows[0]["id"]], model="m",
        )
        llm.chat = AsyncMock(return_value='{"verdict":"uncertain","reason":"表述含糊需人工确认"}')
        res3 = await run_reading_auto_review(ctx)
        assert res3["summary"] == "deferred"
        assert len(alerts) == 1
        assert "保留草稿" in alerts[0]
        still_draft = await svc.store.get_self_summary(draft["id"])
        assert still_draft["status"] == "pending"

        # 再次运行不会重复调用 LLM 或重复发提醒
        llm.chat.reset_mock()
        res4 = await run_reading_auto_review(ctx)
        assert res4["summary"] == "deferred_waiting_human"
        llm.chat.assert_not_awaited()
        assert len(alerts) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_auto_review_defers_overlong_and_excludes_deferred_from_summary(monkeypatch, tmp_path):
    monkeypatch.setattr(config.settings, "reading_enabled", True)
    monkeypatch.setattr(config.settings, "reading_auto_review_enabled", True)
    monkeypatch.setattr(config.settings, "reading_auto_review_summary_every", 3)

    llm = SimpleNamespace(mock=False, chat=AsyncMock(return_value='{"verdict":"pass","reason":"ok"}'))
    db, svc = await _make_service(tmp_path, llm)
    try:
        r_long = await svc.store.create_reflection(topic="超长测试", question="q", context="")
        await db.execute(
            "UPDATE reading_reflections SET answer=?, status='answered', updated_at=strftime('%s','now') WHERE id=?",
            ("甲" * 4000, r_long["id"]),
        )
        ctx = _make_ctx(db, llm, svc)
        res = await run_reading_auto_review(ctx)
        assert res["reflections"]["deferred"] == 1
        row = await svc.store.get_reflection(r_long["id"])
        assert row["decision"] == "defer"
        llm.chat.assert_not_awaited()

        # 开启自动审核时，defer 反思不会被 freshest_reflection 泄漏
        fresh = await svc.store.freshest_reflection()
        assert fresh is None

        # 含非 adopt 来源的 pending 自我总结草稿不能被自动审核通过
        bad_draft = await svc.store.add_self_summary(
            content="基于存疑反思的草稿", source_ids=[r_long["id"]], model="m",
        )
        res_bad = await run_reading_auto_review(ctx)
        assert res_bad["summary"] == "deferred"
        assert (await svc.store.get_self_summary(bad_draft["id"]))["status"] == "pending"
        llm.chat.assert_not_awaited()

        # 已审定（decided）的反思禁止直接 answer_reflection 覆盖继承旧决定
        with pytest.raises(ValueError, match="已完成审定"):
            await svc.answer_reflection(r_long["id"])
    finally:
        await db.close()

