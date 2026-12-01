from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_companion_pipeline import pipeline

from botheart.agent.communication_feedback import _decision
from botheart.agent.reading import autonomous_runner
from botheart.agent.self_review import SelfReview
from botheart.core.db import DB
from botheart.core.json_reply import parse_json_object
from botheart.schemas.message import ChatChannel, ChatMessage, ChannelType, Platform


@pytest.mark.parametrize("raw", [
    '  {"value": {"text": "brace } and escaped \\" quote"}}  ',
    'Output follows: {"value": {"text": "brace } and escaped \\" quote"}} End.',
    'Output follows.\n```JSON\r\n{"value": {"text": "brace } and escaped \\" quote"}}\r\n```\nEnd.',
    '```\n{"value": {"text": "brace } and escaped \\" quote"}}\n```',
])
def test_decodes_one_object(raw):
    assert parse_json_object(raw) == {"value": {"text": 'brace } and escaped " quote'}}


@pytest.mark.parametrize("raw", [
    '', '[]', '"object"', 'null', 'Here: [{"nested": true}]',
    '```json\n[{"nested": true}]\n```',
    'Here: {"outer": {"nested": true}',
    '```json\n{"value": 1}',
    'Here: {} }',
])
def test_rejects_missing_or_invalid_object(raw):
    with pytest.raises(ValueError):
        parse_json_object(raw)


@pytest.mark.parametrize("raw", [
    '{} and {}',
    '{}\n```json\n{}\n```',
    '```json\n{}\n```\nOr:\n```\n{}\n```',
    '```json\n{} {}\n```',
])
def test_reports_ambiguity(raw):
    with pytest.raises(ValueError, match="multiple"):
        parse_json_object(raw)


def test_keeps_default_duplicate_key_behavior():
    assert parse_json_object('Answer: {"value": 1, "value": 2}') == {"value": 2}


def test_feedback_accepts_prose_and_fence_with_exact_shape():
    assert _decision('Decision:\n```json\n{"action":"keep"}\n```', '') == {"action": "keep"}


@pytest.mark.parametrize("raw", [
    '{"action":"clear","action":"keep"}',
    'Decision: {"action":"clear","action":"keep"}',
    'Decision:\n```json\n{"action":"clear","action":"keep"}\n```',
])
def test_feedback_still_rejects_duplicate_keys(raw):
    with pytest.raises(ValueError, match="重复字段"):
        _decision(raw, '')


@pytest.mark.parametrize("body, expected", [
    ('{"verdict":"supported","reason":"evidence","answer":""}', "supported"),
    ('{"verdict":"supported","reason":"evidence"}', "failed"),
])
async def test_review_requires_answer_field_in_prose_wrapped_json(tmp_path, body, expected):
    db = DB(tmp_path / "review.db")
    await db.init()
    try:
        llm = SimpleNamespace(chat=AsyncMock(return_value=f"Review follows:\n```json\n{body}\n```"))
        review = SelfReview(db, llm)
        await review.initialize()
        result = await review.check("person", "channel", "message", "system", "draft", [])
        assert result["verdict"] == expected
        if expected == "supported":
            assert result["answer"] == "draft"
    finally:
        await db.close()


async def test_proactive_contact_accepts_fenced_decision(pipeline, monkeypatch):
    db, orch, llm, adapter = pipeline
    owner = await orch.identity.resolve(Platform.QQBOT, "owner", "Owner")
    await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner'")
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")
    await db.kv_set(channel.key(), "0")
    msg = ChatMessage(platform=channel.platform, channel=channel, sender_id="owner",
                      sender_name="Owner", raw_text="Please follow up tomorrow.")
    await orch._save_history(msg, "user")
    monkeypatch.setattr(llm, "chat", AsyncMock(return_value=(
        'Decision follows:\n```json\n{"contact":true,"reason":"Promised a follow-up",'
        '"text":"Following up as promised."}\n```'
    )))

    assert await orch.proactive_message(owner, channel)
    assert len(adapter.sent) == 1
    row = await db.query_one("SELECT state, text FROM contact_attempts WHERE person_id=?", (owner.id,))
    assert row == {"state": "sent", "text": "Following up as promised."}


async def test_autonomous_reading_accepts_fenced_skip(monkeypatch):
    settings = autonomous_runner.config.settings
    monkeypatch.setattr(settings, "reading_enabled", True)
    monkeypatch.setattr(settings, "reading_autonomous_enabled", True)
    monkeypatch.setattr(autonomous_runner, "archive_work_ids", lambda path: {"work"})
    store = SimpleNamespace(works_with_viewpoints=AsyncMock(return_value=set()), add_event=AsyncMock())
    work = SimpleNamespace(id="work", title="Title", author="Author")
    reading = SimpleNamespace(store=store, catalog={work.id: work})
    db = SimpleNamespace(kv_get=AsyncMock(return_value=None), kv_set=AsyncMock(), query=AsyncMock(return_value=[]))
    llm = SimpleNamespace(mock=False, chat=AsyncMock(return_value='```json\n{"read":false}\n```'))
    ctx = SimpleNamespace(db=db, llm=llm, orchestrator=SimpleNamespace(reading=reading))

    await autonomous_runner.run_autonomous_reading(ctx)

    store.add_event.assert_awaited_once_with(kind="autonomous_skipped", detail="心选择本轮不阅读")
