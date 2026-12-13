import asyncio
import hashlib
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from botheart.agent.orchestrator import AgentOrchestrator
from botheart.config import settings
from botheart.core.approval import ApprovalService
from botheart.core.bus import EVENT_APPROVAL_REQUESTED, EventBus
from botheart.core.db import DB
from botheart.plugins.builtin.approval import allow, pending, plugin, reject
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, OutgoingMessage, Platform, Segment, SegmentType, text_segment


def group(channel_id, platform=Platform.QQBOT):
    return ChatChannel(platform=platform, channel_type=ChannelType.GROUP, channel_id=channel_id)


@pytest.fixture
async def approval(tmp_path):
    db = DB(tmp_path / 'approvals.db')
    await db.init()
    bus = EventBus()
    service = ApprovalService(db, bus)
    try:
        yield service
    finally:
        await service.stop()
        await db.close()


async def test_pending_cap_per_requester_is_atomic_across_channels(approval):
    cards = []

    async def record(card):
        cards.append(card)

    approval.bus.subscribe(EVENT_APPROVAL_REQUESTED, record)
    results = await asyncio.gather(*(
        approval.request('tool', {'i': i}, group(str(i)), 'member', '成员')
        for i in range(4)
    ))
    assert sum(result.startswith('[审批已满]') for result in results) == 1
    assert len(await approval.list()) == len(cards) == 3
    assert (await approval.request('tool', {'i': 0}, group('0', Platform.COMPANION), 'member', '成员')).startswith('[审批中]')


async def test_pending_cap_per_channel_and_owner_exemption(approval):
    channel = group('group')
    for i in range(5):
        assert (await approval.request('tool', {'i': i}, channel, str(i), '成员')).startswith('[审批中]')
    assert (await approval.request('tool', {'i': 5}, channel, '5', '成员')).startswith('[审批已满]')
    for i in range(4):
        result = await approval.request('tool', {'i': i}, channel, 'owner', '主人', requester_is_owner=True)
        assert result.startswith('[审批中]')
    assert len(await approval.list(status='pending')) == 9


async def test_zero_caps_disable_pending_limits(approval, monkeypatch):
    monkeypatch.setattr(settings, 'approval_max_pending_per_requester', 0)
    monkeypatch.setattr(settings, 'approval_max_pending_per_channel', 0)
    for i in range(6):
        result = await approval.request('tool', {'i': i}, group('one'), 'member', '成员')
        assert result.startswith('[审批中]')
    assert len(await approval.list(status='pending')) == 6


async def test_identical_request_deduplicates_at_cap(approval):
    channel = group('group')
    first = await approval.request('tool', {'a': [1], 'b': 2}, channel, 'member', '成员')
    for i in range(2):
        await approval.request('tool', {'i': i}, channel, 'member', '成员')
    repeat = await approval.request('tool', {'b': 2, 'a': [1]}, channel, 'member', '成员')
    assert re.search(r'ap_[a-f0-9]+', first).group() in repeat
    assert len(await approval.list(status='pending')) == 3


async def test_reject_cooldown_is_scoped_and_expires(approval):
    channel = group('one')
    first = await approval.request('tool', {}, channel, 'member', '成员')
    approval_id = re.search(r'ap_[a-f0-9]+', first).group()
    assert await approval.decide(approval_id, 'reject', 'owner')
    other_channel = group('two')
    blocked = await approval.request('tool', {'different': True}, other_channel, 'member', '成员')
    assert '冷却' in blocked
    assert len(await approval.list()) == 1
    assert (await approval.request('other_tool', {}, other_channel, 'member', '成员')).startswith('[审批中]')
    assert (await approval.request('tool', {}, other_channel, 'other', '其他')).startswith('[审批中]')
    await approval.db.execute('UPDATE approvals SET decided_at=decided_at-301 WHERE id=?', (approval_id,))
    assert (await approval.request('tool', {}, other_channel, 'member', '成员')).startswith('[审批中]')


async def test_allow_refuses_oversized_args_but_reject_is_available(approval):
    result = await approval.request('tool', {'text': '长' * 5000}, group('one'), 'member', '成员')
    approval_id = re.search(r'ap_[a-f0-9]+', result).group()
    ctx = SimpleNamespace(approval=approval)
    msg = SimpleNamespace(channel=ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE,
                                             channel_id='owner'), sender_name='主人', sender_id='owner')
    assert '面板' in await allow(ctx, msg, approval_id)
    assert (await approval.get(approval_id))['status'] == 'pending'
    assert '已拒绝' in await reject(ctx, msg, approval_id)


async def test_allow_accepts_arguments_at_configured_limit(approval, monkeypatch):
    args = {'text': '你好'}
    monkeypatch.setattr(settings, 'approval_qq_max_args_chars', len(json.dumps(args, ensure_ascii=False)))
    result = await approval.request('tool', args, group('one'), 'member', '成员')
    approval_id = re.search(r'ap_[a-f0-9]+', result).group()
    msg = SimpleNamespace(channel=ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE,
                                             channel_id='owner'), sender_name='主人', sender_id='owner')
    assert '已批准' in await allow(SimpleNamespace(approval=approval), msg, approval_id)
    assert (await approval.get(approval_id))['status'] == 'approved'


@pytest.mark.parametrize('length', [500, 1600])
async def test_card_and_pending_show_complete_args_or_panel_only(approval, monkeypatch, length):
    async def send(channel, segments):
        sent.extend(segment.data['text'] for segment in segments)

    sent = []
    monkeypatch.setattr(type(settings), 'owner_bindings', lambda self: [('qqbot', 'owner')])
    orch = SimpleNamespace(adapters={Platform.QQBOT: SimpleNamespace(send=send)})

    async def notify(payload):
        await AgentOrchestrator._on_approval_requested(orch, payload)

    approval.bus.subscribe(EVENT_APPROVAL_REQUESTED, notify)
    args = {'text': '长' * length}
    await approval.request('tool', args, group('one'), 'member', '成员')
    card, = sent
    msg = SimpleNamespace(channel=ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE,
                                             channel_id='owner'))
    listed = await pending(SimpleNamespace(approval=approval), msg, '')
    serialized = json.dumps(args, ensure_ascii=False)
    encoded = serialized.encode('utf-8')
    assert str(len(encoded)) in card
    assert hashlib.sha256(encoded).hexdigest()[:12] in card
    if length <= 1500:
        assert serialized in card and serialized in listed
        assert '审核通过 ap_' in card
    else:
        assert '仅可在面板审批页批准' in card and '仅可在面板审批页批准' in listed
        assert '审核通过' not in card


async def _seed_consent_msg(approval, msg: ChatMessage) -> None:
    await approval.db.execute(
        "INSERT OR IGNORE INTO messages(id, channel_key, role, content, ts, recalled_at, restored_at) VALUES(?,?,?,?,?,?,?)",
        (msg.id, msg.channel.key(), "user", msg.raw_text or "", msg.timestamp, 0, 0),
    )


@pytest.mark.parametrize('text, owner, private, quoted, outcome', [
    ('好，审核通过。', True, True, False, 'approved'),
    ('我同意执行', True, True, False, 'approved'),
    ('审核通过', False, True, False, 'pending'),
    ('审核通过', True, False, False, 'pending'),
    ('审核通过', True, True, True, 'pending'),
    ('不要审核通过', True, True, False, 'pending'),
    ('“审核通过”是什么意思？', True, True, False, 'pending'),
])
async def test_plain_approval_requires_direct_owner_consent(approval, text, owner, private, quoted, outcome):
    await approval.request('tool', {}, group('one'), 'member', '成员')
    item, = await approval.list(status='pending')
    channel = (ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
               if private else group('one'))
    msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner', sender_name='主人',
                      raw_text=text, segments=[Segment(type=SegmentType.REPLY)] if quoted else [])
    await _seed_consent_msg(approval, msg)

    async def is_owner(msg):
        return owner

    review = AsyncMock(return_value='OTHER')
    ctx = SimpleNamespace(approval=approval, is_owner=is_owner, llm=SimpleNamespace(chat=review))
    rule, = plugin.rules
    await rule.fn(ctx, msg)
    if not owner or not private or quoted:
        review.assert_not_awaited()
    assert (await approval.get(item['id']))['status'] == outcome


async def test_implicit_approval_does_not_cross_new_or_concurrent_requests(approval):
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner', sender_name='主人',
                      raw_text='审核通过', timestamp=0)

    async def is_owner(msg):
        return True

    await approval.request('first', {}, group('one'), 'member', '成员')
    first, = await approval.list(status='pending')
    rule, = plugin.rules
    assert '早于' in await rule.fn(SimpleNamespace(approval=approval, is_owner=is_owner), msg)
    await approval.request('second', {}, group('one'), 'member', '成员')
    assert not await approval.decide(first['id'], 'approve', 'owner', only_pending=True)
    assert len(await approval.list(status='pending')) == 2


async def test_plain_approval_disambiguates_and_enforces_preview_limit(approval):
    await approval.request('large', {'text': '长' * 5000}, group('one'), 'member', '成员')
    await approval.request('small', {}, group('one'), 'member', '成员')
    small, large = await approval.list(status='pending')
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner', sender_name='主人')

    async def is_owner(msg):
        return True

    ctx = SimpleNamespace(approval=approval, is_owner=is_owner)
    rule, = plugin.rules
    await _seed_consent_msg(approval, msg)
    assert '审批号' in await rule.fn(ctx, msg.model_copy(update={'raw_text': '审核通过'}))
    assert '已批准' in await rule.fn(ctx, msg.model_copy(update={'raw_text': f"审核通过 {small['id']}"}))
    assert '面板' in await rule.fn(ctx, msg.model_copy(update={'raw_text': '审核通过'}))
    assert (await approval.get(large['id']))['status'] == 'pending'


@pytest.mark.parametrize('owner_checks, result, expected', [
    ([True, True], 'APPROVE', 'approved'),
    ([False], 'APPROVE', 'pending'),
    ([True, False], 'APPROVE', 'pending'),
    ([True], 'OTHER', 'pending'),
    ([True], 'APPROVE\nOTHER', 'pending'),
    ([True], TimeoutError(), 'pending'),
])
async def test_semantic_approval_keeps_identity_and_decision_checks(approval, owner_checks, result, expected):
    await approval.request('tool', {'private': 'fixture-only secret'}, group('one'), 'member', '成员')
    item, = await approval.list(status='pending')
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    # 不带审批号的自由文本不得调用语义分类或自动放行，防止普通私聊误批群内他人高危请求
    unaddressed = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner', sender_name='主人',
                              raw_text='这项我看过了，按这个执行吧。')
    noop_classify = AsyncMock(return_value='APPROVE')
    rule, = plugin.rules
    await rule.fn(SimpleNamespace(approval=approval, is_owner=AsyncMock(return_value=True), llm=SimpleNamespace(chat=noop_classify)), unaddressed)
    noop_classify.assert_not_awaited()
    assert (await approval.get(item['id']))['status'] == 'pending'

    text = f"这项 {item['id']} 我看过了，按这个执行吧。"
    msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner', sender_name='主人', raw_text=text)
    await _seed_consent_msg(approval, msg)
    classify = AsyncMock(side_effect=result if isinstance(result, Exception) else None, return_value=result)
    ctx = SimpleNamespace(approval=approval, is_owner=AsyncMock(side_effect=owner_checks), llm=SimpleNamespace(chat=classify))
    await rule.fn(ctx, msg)
    assert (await approval.get(item['id']))['status'] == expected
    if owner_checks[0]:
        classify.assert_awaited_once()
        prompt = classify.await_args.args[0]
        assert prompt[-1] == {'role': 'user', 'content': text}
        assert all('fixture-only secret' not in entry['content'] for entry in prompt)
    else:
        classify.assert_not_awaited()


async def test_semantic_consent_never_switches_to_new_pending_item(approval):
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await approval.request('first', {}, group('one'), 'member', '成员')
    first, = await approval.list(status='pending')
    msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner', sender_name='主人',
                      raw_text=f"这个 {first['id']} 我看过了，可以按原样执行。")

    async def classify(*args, **kwargs):
        assert await approval.decide(first['id'], 'reject', 'owner')
        await approval.request('second', {}, group('one'), 'member', '成员')
        return 'APPROVE'

    rule, = plugin.rules
    ctx = SimpleNamespace(approval=approval, is_owner=AsyncMock(return_value=True), llm=SimpleNamespace(chat=classify))
    await rule.fn(ctx, msg)
    second, = await approval.list(status='pending')
    assert second['tool_name'] == 'second'


class ApprovalAdapter:
    connected = True

    def __init__(self):
        self.outcome = 'sent'
        self.delivered = []

    async def send(self, channel, segments):
        if self.outcome in ('sent', 'partial'):
            text = segments[0].data['text']
            if self.outcome == 'partial':
                text = text.split('\n', 1)[0]
                segments = [text_segment(text)]
            self.delivered.append((channel.key(), text))
            return OutgoingMessage(channel=channel, segments=segments, group_msg_id=str(len(self.delivered)))
        return OutgoingMessage(channel=channel, delivery_uncertain=self.outcome == 'unknown',
                               delivery_offline=self.outcome == 'offline')


@pytest.fixture
async def approval_dispatch(approval, monkeypatch):
    adapter = ApprovalAdapter()
    executed = []

    async def invoke_tool(name, args, *, msg, channel_key):
        executed.append((name, channel_key))
        return '结果：42'

    monkeypatch.setattr(type(settings), 'owner_bindings', lambda self: [('qqbot', 'owner')])
    orch = AgentOrchestrator(
        bus=approval.bus, db=approval.db, llm=None, persona_mgr=None, emotion=None,
        memory_store=None, recall_svc=None, consolidator=None, plugins=SimpleNamespace(invoke_tool=invoke_tool),
        sandbox=None, identity=None, adapters={Platform.QQBOT: adapter}, approval=approval,
    )
    await orch.start()
    try:
        yield approval, adapter, executed
    finally:
        await orch.stop()


@pytest.mark.parametrize('outcome', ['sent', 'partial', 'unknown'])
async def test_approval_request_reports_only_confirmed_owner_notifications(approval_dispatch, outcome):
    approval, adapter, _ = approval_dispatch
    adapter.outcome = outcome
    text = await approval.request('tool', {}, group('source'), 'member', '成员')
    assert ('已通知主人' in text) == (outcome == 'sent')
    if outcome != 'sent':
        assert '面板' in text
    assert len(await approval.list('pending')) == 1


async def test_approval_from_disabled_source_leaves_a_denial_and_recovers_only_notice(approval_dispatch):
    approval, adapter, executed = approval_dispatch
    source = group('source')
    await approval.db.kv_set(source.key(), '1')
    await approval.request('tool', {}, source, 'member', '成员')
    item, = await approval.list('pending')
    assert await approval.decide(item['id'], 'approve', 'owner')
    item = await approval.get(item['id'])
    assert item['dispatch_state'] == 'blocked' and item['result_state'] == 'queued'
    owner = SimpleNamespace(channel=ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE,
                                                channel_id='owner'))
    status = await pending(SimpleNamespace(approval=approval), owner, item['id'])
    assert '停用' in status and '未执行' in status
    assert not executed
    assert all(key != source.key() for key, _ in adapter.delivered)

    await approval.db.kv_set(source.key(), '0')
    restarted = ApprovalService(approval.db, approval.bus)
    await restarted.resume_queued(lambda platform: True, wait=False)
    await restarted.resume_queued(lambda platform: True, wait=False)
    assert not executed
    notice, = [text for key, text in adapter.delivered if key == source.key()]
    assert '停用' in notice and '未执行' in notice
    assert (await restarted.get(item['id']))['result_state'] == 'sent'


@pytest.mark.parametrize('outcome', ['already_offline', 'offline', 'unknown', 'partial'])
async def test_approval_result_recovery_does_not_reexecute_tool(approval_dispatch, outcome):
    approval, adapter, executed = approval_dispatch
    source = group('source')
    await approval.db.kv_set(source.key(), '0')
    await approval.request('tool', {}, source, 'member', '成员')
    item, = await approval.list('pending')
    if outcome == 'already_offline':
        adapter.connected = False
    else:
        adapter.outcome = outcome
    assert await approval.decide(item['id'], 'approve', 'owner')
    saved = await approval.get(item['id'])
    assert saved['dispatch_state'] == 'processed'
    assert saved['result_state'] == ('unknown' if outcome in ('unknown', 'partial') else 'queued')
    if outcome != 'partial':
        assert await approval.db.query("SELECT content FROM messages WHERE origin='approval'") == []

    restarted = ApprovalService(approval.db, approval.bus)
    adapter.connected = True
    adapter.outcome = 'sent'
    await asyncio.gather(*(restarted.resume_queued(lambda platform: True, wait=False) for _ in range(2)))
    assert executed == [('tool', source.key())]
    delivered = [text for key, text in adapter.delivered if key == source.key()]
    history = await approval.db.query("SELECT content FROM messages WHERE origin='approval'")
    if outcome == 'unknown':
        assert delivered == history == []
    elif outcome == 'partial':
        message, = delivered
        assert '结果：42' not in message and history == [{'content': message}]
    else:
        message, = delivered
        assert '结果：42' in message and history == [{'content': message}]


async def test_upgrade_retains_legacy_approval_dispatch_states(tmp_path, monkeypatch):
    from botheart.core import db as db_module
    from botheart.core.bus import EVENT_APPROVAL_DECIDED

    db = DB(tmp_path / 'installed.db')
    try:
        with monkeypatch.context() as patch:
            patch.setattr(db_module, '_MIGRATIONS', db_module._MIGRATIONS[:4])
            await db.init()
            await db.execute(
                "INSERT INTO approvals(id,tool_name,status,platform,channel_key,dispatch_state) VALUES"
                " ('old_done','legacy','approved','qqbot','qqbot:group:source','processed'),"
                " ('old_claimed','legacy','approved','qqbot','qqbot:group:source','claimed'),"
                " ('old_queued','legacy','approved','qqbot','qqbot:group:source','queued')",
            )
        await db.init()
        bus = EventBus()
        service = ApprovalService(db, bus)
        executions = []

        async def complete(payload):
            executions.append(payload['id'])
            await service.complete_decision(payload['id'], payload['channel_key'], '旧队列的执行结果')

        bus.subscribe(EVENT_APPROVAL_DECIDED, complete)
        await service.resume_queued(lambda platform: True, wait=False)
        assert executions == ['old_queued']
        for approval_id, dispatch_state in [('old_done', 'processed'), ('old_claimed', 'claimed')]:
            item = await service.get(approval_id)
            assert item['dispatch_state'] == dispatch_state
            assert item['result_state'] is None and item['result_text'] == ''
        item = await service.get('old_queued')
        assert item['dispatch_state'] == 'processed' and item['result_text'] == '旧队列的执行结果'
        assert item['result_state'] == 'queued'
    finally:
        await db.close()
