from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from botheart.agent import orchestrator
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.self_review import SelfReview
from botheart.config import settings
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.guardrails import GuardrailBlocked
from botheart.identity import IdentityResolver
from botheart.schemas.message import ChatChannel, ChannelType, ChatMessage, OutgoingMessage, Platform, Segment, SegmentType


class ServiceUnavailable(Exception):
    status_code = 503


@pytest.fixture
async def conversation(tmp_path, monkeypatch):
    db = DB(tmp_path / 'conversation.db')
    await db.init()
    monkeypatch.setattr(orchestrator, '_MODEL_RETRY_DELAY_S', 0, raising=False)
    monkeypatch.setattr(settings, 'communication_feedback_enabled', False)
    monkeypatch.setattr(settings, 'video_channels', '')
    monkeypatch.setattr(settings, 'rate_cool_down_s', 0)
    monkeypatch.setattr(settings, 'rate_limit_per_min', 0)
    adapter = SimpleNamespace(send=AsyncMock())

    async def confirm(channel, segments):
        return OutgoingMessage(channel=channel, segments=segments, group_msg_id='confirmed')

    adapter.send.side_effect = confirm
    agent = AgentOrchestrator(
        bus=EventBus(), db=db, llm=SimpleNamespace(mock=False), persona_mgr=None,
        emotion=SimpleNamespace(observe=AsyncMock()), memory_store=None,
        recall_svc=SimpleNamespace(embed_query=AsyncMock(side_effect=RuntimeError('stop after building input'))),
        consolidator=None, plugins=SimpleNamespace(dispatch_message=AsyncMock(return_value=False)),
        sandbox=None, identity=IdentityResolver(db), adapters={Platform.QQBOT: adapter}, approval=None,
    )
    try:
        yield agent, adapter
    finally:
        await db.close()


def inbound(channel_type=ChannelType.PRIVATE, **kwargs):
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=channel_type, channel_id='test')
    return ChatMessage(platform=channel.platform, channel=channel, sender_id='sender',
                       sender_name='Sender', raw_text='Test input', msg_id='upstream-id', **kwargs)


@pytest.mark.parametrize('platform', [Platform.QQ, Platform.QQBOT])
async def test_first_connection_replays_only_unstarted_messages_for_platform(conversation, monkeypatch, platform):
    import asyncio

    from botheart.adapters.qqbot.adapter import QQBotAdapter
    from botheart.core.bus import EVENT_ADAPTER_CONNECTED

    monkeypatch.setattr(settings, 'recovery_enabled', True)
    agent, _ = conversation
    channel = ChatChannel(platform=platform, channel_type=ChannelType.PRIVATE, channel_id='test')
    pending = inbound().model_copy(update={'channel': channel, 'platform': platform, 'msg_id': 'pending'})
    attempted = pending.model_copy(update={'id': 'attempted', 'msg_id': 'attempted'})
    other = inbound().model_copy(update={'id': 'other', 'msg_id': 'other'})
    if platform == Platform.QQBOT:
        other = other.model_copy(update={'platform': Platform.QQ, 'channel': channel.model_copy(update={'platform': Platform.QQ})})
    await agent.db.kv_set(channel.key(), '0')
    await agent._admit_inbound(pending, 'pending')
    await agent._admit_inbound(attempted, 'replying')
    await agent._admit_inbound(other, 'pending')
    monkeypatch.setattr(agent, '_should_respond', AsyncMock(return_value=True))
    sent = asyncio.Event()

    async def confirm(msg, person):
        assert msg.id == pending.id
        sent.set()
        return True

    replies = AsyncMock(side_effect=confirm)
    monkeypatch.setattr(agent, '_reply', replies)
    await agent.start()
    try:
        if platform == Platform.QQBOT:
            adapter = QQBotAdapter(agent.bus, db=agent.db)
            assert await adapter._ensure_db() is agent.db
            await adapter._on_event('READY', {})
        else:
            await agent.bus.emit(EVENT_ADAPTER_CONNECTED, {'platform': platform.value})
        await asyncio.wait_for(sent.wait(), timeout=1)
        await agent.handle_message(pending)
        replies.assert_awaited_once()
        rows = await agent.db.query('SELECT platform_msg_id,inbound_phase FROM messages')
        assert {row['platform_msg_id']: row['inbound_phase'] for row in rows} == {
            'pending': 'done', 'attempted': 'replying', 'other': 'pending',
        }
    finally:
        await agent.stop()


@pytest.mark.parametrize('channel_type, sends', [(ChannelType.PRIVATE, 1), (ChannelType.GROUP, 0)])
@pytest.mark.parametrize('failure', [orchestrator.HistoryContextBlocked('test'), GuardrailBlocked('test')])
async def test_pause_notice_stays_out_of_platform_history(conversation, monkeypatch, channel_type, sends, failure):
    agent, adapter = conversation
    msg = inbound(channel_type)
    await agent._save_history(msg, 'user')
    monkeypatch.setattr(agent, '_generate_reply_inner', AsyncMock(side_effect=failure))

    await agent._reply_inner(msg, SimpleNamespace(id='sender'), 0, [], False)

    assert adapter.send.await_count == sends
    assert [row['role'] for row in await agent.db.query('SELECT role FROM messages')] == ['user']
    agent.emotion.observe.assert_not_awaited()


async def test_console_pause_returns_notice_and_saves_only_input(conversation, monkeypatch):
    agent, _ = conversation
    monkeypatch.setattr(agent, '_generate_reply_inner', AsyncMock(side_effect=orchestrator.HistoryContextBlocked('test')))

    assert '对话已暂停' in await agent.handle_text('Test input')
    assert await agent.db.query('SELECT role, content FROM messages') == [{'role': 'user', 'content': 'Test input'}]


async def test_companion_pause_returns_notice_and_saves_only_input(conversation, monkeypatch):
    agent, _ = conversation
    person = await agent.identity.resolve(Platform.QQBOT, 'sender', 'Sender')
    channel = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id='device')
    monkeypatch.setattr(agent, '_generate_reply_inner', AsyncMock(side_effect=orchestrator.HistoryContextBlocked('test')))

    assert '对话已暂停' in await agent.handle_companion(channel, person.id, 'Test input')
    assert await agent.db.query('SELECT role, content FROM messages') == [{'role': 'user', 'content': 'Test input'}]


@pytest.mark.parametrize('failures, archived', [(1, 2), (4, 0)])
async def test_compaction_retries_temporary_failures_with_a_bound(conversation, failures, archived):
    agent, _ = conversation
    msg = inbound()
    channel = msg.channel.key()
    await agent.db.execute_many('INSERT INTO messages(id, channel_key, role, content, ts) VALUES(?,?,?,?,?)', [
        ('old-user', channel, 'user', 'Original question', 1),
        ('old-assistant', channel, 'assistant', 'Original answer', 2),
    ])
    agent.llm.chat = AsyncMock(side_effect=[ServiceUnavailable()] * failures + ['{"summary":"Summary"}'])

    if archived:
        assert await agent._compact_history_locked(channel, 1) == archived
    else:
        with pytest.raises(ServiceUnavailable):
            await agent._compact_history_locked(channel, 1)
        assert await agent._compact_history_locked(channel, 1) == 0

    assert agent.llm.chat.await_count == (2 if archived else 4)
    assert sum(row['archived'] for row in await agent.db.query('SELECT archived FROM messages')) == archived
    assert (await agent._get_compacted(channel) or {}).get('summary') == ('Summary' if archived else None)


async def test_compaction_can_resume_after_interrupted_backoff(conversation, monkeypatch):
    import asyncio

    agent, _ = conversation
    channel = inbound().channel.key()
    await agent.db.execute_many('INSERT INTO messages(id, channel_key, role, content, ts) VALUES(?,?,?,?,?)', [
        ('old-user', channel, 'user', 'Question', 1), ('old-assistant', channel, 'assistant', 'Answer', 2),
    ])
    agent.llm.chat = AsyncMock(side_effect=[ServiceUnavailable(), '{"summary":"Recovered"}'])

    async def interrupt(_):
        raise asyncio.CancelledError

    with monkeypatch.context() as fault:
        fault.setattr(orchestrator.asyncio, 'sleep', interrupt)
        with pytest.raises(asyncio.CancelledError):
            await agent._compact_history_locked(channel, 1)

    prior = agent.db
    reopened = DB(prior.path)
    await reopened.init()
    try:
        agent.db = reopened
        assert await agent._compact_history_locked(channel, 1) == 2
        assert (await agent._get_compacted(channel))['summary'] == 'Recovered'
    finally:
        agent.db = prior
        await reopened.close()


async def test_unstructured_compaction_remains_history_without_becoming_a_memory(conversation, monkeypatch):
    agent, _ = conversation
    channel = inbound().channel.key()
    await agent.db.execute_many('INSERT INTO messages(id, channel_key, role, content, ts) VALUES(?,?,?,?,?)', [
        ('old-user', channel, 'user', 'Original question', 1),
        ('old-assistant', channel, 'assistant', 'Original answer', 2),
    ])
    agent.llm.chat = AsyncMock(return_value='非 JSON 的历史文本')
    persist = AsyncMock()
    monkeypatch.setattr(agent, '_persist_compaction_memory', persist)
    assert await agent._compact_history_locked(channel, 1) == 2
    compacted = await agent._get_compacted(channel)
    assert compacted['summary'] == '非 JSON 的历史文本'
    assert compacted['unstructured'] is True and compacted['memory_eligible'] is False
    persist.assert_not_awaited()


async def test_model_stream_retries_once_before_any_output(monkeypatch):
    monkeypatch.setattr(orchestrator, '_MODEL_RETRY_DELAY_S', 0)
    attempts = 0

    async def stream():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ServiceUnavailable
        yield 'partial'
        raise ServiceUnavailable

    result = orchestrator._stream_with_initial_retry(stream, retries=1)
    assert await anext(result) == 'partial'
    with pytest.raises(ServiceUnavailable):
        await anext(result)
    assert attempts == 2


@pytest.mark.parametrize('failure', [RuntimeError('permanent'), GuardrailBlocked('restricted')])
async def test_model_stream_does_not_retry_permanent_failures(failure):
    attempts = 0

    async def stream():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise failure
        yield 'unexpected retry'

    with pytest.raises(type(failure)):
        await anext(orchestrator._stream_with_initial_retry(stream, retries=1))

    assert attempts == 1


async def test_identity_failure_preserves_the_raw_input(conversation, monkeypatch):
    agent, _ = conversation
    msg = inbound()
    monkeypatch.setattr(agent.identity, 'resolve', AsyncMock(side_effect=RuntimeError('identity unavailable')))

    await agent.handle_message(msg)
    await agent.handle_message(msg)

    assert await agent.db.query('SELECT content, platform_msg_id FROM messages') == [
        {'content': 'Test input', 'platform_msg_id': 'upstream-id'},
    ]


@pytest.mark.parametrize('recalled, expected', [(False, 'Test input（图片内容：A blue bicycle）'), (True, 'Test input')])
async def test_image_description_is_durable_for_live_inputs(conversation, monkeypatch, recalled, expected):
    agent, _ = conversation
    msg = inbound(segments=[Segment(type=SegmentType.IMAGE, data={'url': 'https://example.invalid/picture'})])
    await agent._save_history(msg, 'user')
    if recalled:
        await agent.db.execute('UPDATE messages SET recalled_at=1, archived=1 WHERE id=?', (msg.id,))
    monkeypatch.setattr(agent, '_look_image', AsyncMock(return_value='A blue bicycle'))

    with pytest.raises(RuntimeError, match='stop after building input'):
        await agent._generate_reply_inner(msg, SimpleNamespace(id='sender'))

    row = await agent.db.query_one('SELECT content, platform_msg_id FROM messages WHERE id=?', (msg.id,))
    assert row == {'content': expected, 'platform_msg_id': msg.msg_id}
    if not recalled:
        assert [turn.content for turn in await agent._load_history(msg.channel.key())] == [expected]


@pytest.mark.parametrize('raw, verdict, answer', [
    ('```json\n{"verdict":"supported","reason":"evidence","answer":"ignored"}\n```', 'supported', 'original draft'),
    ('```\n{"verdict":"corrected","reason":"evidence","answer":"revised"}\n```', 'corrected', 'revised'),
    ('```JSON\r\n{"verdict":"insufficient","reason":"evidence","answer":"missing source"}\r\n```', 'insufficient', 'missing source'),
    ('```json\n{"verdict":"corrected","reason":"evidence"}\n```', 'failed', None),
    ('```json\n{"verdict":"supported","reason":" "}\n```', 'failed', None),
    ('```json\n[{}]\n```', 'failed', None),
    ('extra text\n```json\n{"verdict":"supported","reason":"evidence"}\n```', 'failed', None),
])
async def test_evidence_review_accepts_only_valid_objects(conversation, raw, verdict, answer):
    agent, _ = conversation
    review = SelfReview(agent.db, SimpleNamespace(chat=AsyncMock(return_value=raw)))
    await review.initialize()

    result = await review.check('person', 'channel', 'msg', 'system', 'original draft', [])

    assert result['verdict'] == verdict
    assert result['answer'] == (answer or '这次证据核验未能完成，我暂时不能据此给出确定结论。')
    assert await agent.db.query_one('SELECT verdict, answer FROM self_reviews') == {
        'verdict': verdict, 'answer': result['answer'],
    }


@pytest.mark.parametrize('name, args, expected', [
    ('public_fetch', '{"url":"https://example.org/docs"}', '文档内容'),
    ('public_fetch', '{"url":"https://example.org/docs?rkey=secret"}', '执行失败：公开 URL 无效或包含凭据'),
    ('web_search', '{"query":"公开文档"}', '文档内容'),
    ('sandbox_download', '{"urls":["https://example.org/docs"],"code":"print(1)"}', '[审批中]'),
    ('sandbox_shell', '{"commands":"pip install example"}', '[审批中]'),
])
async def test_public_reads_skip_model_gate_but_code_requires_consent(conversation, monkeypatch, name, args, expected):
    agent, _ = conversation
    monkeypatch.setattr(settings, 'sandbox_requires_approval', False)
    monkeypatch.setattr(agent, '_sandbox_capability_error', lambda name: None)
    agent.llm.chat = AsyncMock(side_effect=AssertionError('模型不应决定工具权限'))
    agent.plugins.requires_approval = lambda name: False
    agent.plugins.invoke_tool = AsyncMock(return_value='文档内容')
    agent.plugins._is_owner = AsyncMock(return_value=True)
    agent.approval = SimpleNamespace(request=AsyncMock(return_value='[审批中]'))

    assert await agent._exec_tool(name, args, inbound()) == expected


async def test_single_source_skips_review_and_failed_review_reports_verified_reads(conversation, monkeypatch):
    agent, _ = conversation
    review = AsyncMock(return_value={'id': 'review', 'verdict': 'failed', 'reason': 'unavailable'})
    monkeypatch.setattr(agent.self_review, 'check', review)
    first = {'tool': 'public_fetch', 'arguments': '{"url":"https://example.org/one"}', 'result': '文档一'}
    second = {'tool': 'public_fetch', 'arguments': '{"url":"https://example.org/two"}', 'result': '文档二'}
    msg, person = inbound(), SimpleNamespace(id='sender')
    assert await agent._finish_work_reply(msg, person, '', '文档摘要', [first]) == '文档摘要'
    review.assert_not_awaited()
    answer = await agent._finish_work_reply(msg, person, '', '未经复核的综合结论', [first, second], ['已登记提醒'])
    review.assert_awaited_once()
    assert '已取得 2 项工具结果' in answer and '未经复核的综合结论' not in answer
    assert '已登记提醒' in answer
