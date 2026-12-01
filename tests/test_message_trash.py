from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from botheart.agent.types import AgentResult
from botheart.config import Settings
from botheart.memory import MemoryStore, VectorStore
from botheart.schemas.message import ChatChannel, ChannelType, Platform
from botheart.schemas.message import Segment, SegmentType
from botheart.web import WebDeps, create_web_app
from scripts.migrate_napcat_to_qqbot import main as migrate_channel
from test_conversation_repairs import conversation, inbound


@pytest.fixture
async def trash_panel(conversation):
    agent, adapter = conversation
    memory = MemoryStore(agent.db, VectorStore('trash-tests', 'http://127.0.0.1:1', lambda _: None))
    config = Settings(admin_token='fixture-trash-access', _env_file=None)
    app = create_web_app(WebDeps(db=agent.db, llm=None, memory=memory, settings=config))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                           headers={'Authorization': f'Bearer {config.admin_token}'}) as client:
        yield agent, adapter, client


async def change(client, route, channel, ids):
    response = await client.post('/api/' + route, json={'channel_key': channel, 'message_ids': ids})
    assert response.status_code == 200, response.text
    return response.json()['messages']


async def test_cursor_survives_restoring_its_boundary(trash_panel):
    agent, _, client = trash_panel
    key = inbound().channel.key()
    ids = [f'id-{index:02}' for index in range(52)]
    await agent.db.execute_many('INSERT INTO messages(id,channel_key,role,content,ts) VALUES(?,?,?,?,?)',
                                [(ident, key, 'user', ident, index + 1) for index, ident in enumerate(ids)])
    assert await change(client, 'message-trash', key, ids) == 52
    await agent.db.execute('UPDATE message_trash SET deleted_at=10 WHERE channel_key=?', (key,))
    await agent.db.execute('UPDATE message_trash SET deleted_at=9 WHERE id=?', (ids[0],))

    scope = {'channel_key': key}
    page = (await client.get('/api/message-trash', params=scope)).json()
    assert page['has_more'] and [item['id'] for item in page['items']] == ids[1:51]
    cursor = page['next_cursor']
    assert cursor == {'before_deleted_at': 10, 'before_id': ids[50]}
    assert await change(client, 'message-trash/restore', key, [ids[50]]) == 1
    tail = (await client.get('/api/message-trash', params={**scope, **cursor})).json()
    assert [item['id'] for item in tail['items']] == [ids[51], ids[0]]
    assert not tail['has_more'] and tail['next_cursor'] is None
    for invalid in ({'before_id': ids[50]}, {**cursor, 'offset': 50}, {**cursor, 'before_deleted_at': 'nan'}):
        assert (await client.get('/api/message-trash', params={**scope, **invalid})).status_code == 422


async def test_restore_is_visible_only_in_history_and_purge_keeps_replay_fence(trash_panel):
    agent, _, client = trash_panel
    msg = inbound()
    key = msg.channel.key()
    await agent._save_history(msg, 'user')
    await agent.db.kv_set('compacted:' + key, '{"summary":"withdrawn original"}')
    assert await change(client, 'message-trash', key, [msg.id]) == 1
    assert await agent._get_compacted(key) is None
    assert not await agent._save_history(msg.model_copy(update={'id': 'replayed'}), 'user')
    await agent._on_message_recalled({'message_id': msg.msg_id, 'channel_key': key})
    assert await change(client, 'message-trash/restore', key, [msg.id]) == 1

    active = (await client.get('/api/messages', params={'channel_key': key})).json()['items']
    assert [(item['id'], item['content']) for item in active] == [(msg.id, msg.raw_text)]
    assert active[0]['restored_at'] > 0
    restored = await agent.db.query_one(
        'SELECT archived,recalled_at,experience_skip,inbound_phase FROM messages WHERE id=?', (msg.id,),
    )
    assert restored['archived'] == restored['experience_skip'] == 1
    assert restored['inbound_phase'] == 'done' and restored['recalled_at'] > 0
    history, compacted = await agent._prepare_history(msg.model_copy(update={'id': 'next-turn', 'msg_id': 'next'}))
    assert history == [] and compacted is None
    quote = msg.model_copy(update={'msg_id': 'quote', 'segments': [
        Segment(type=SegmentType.REPLY, data={'id': msg.msg_id, 'text': msg.raw_text}),
    ]})
    assert await agent._quoted_context(quote) is None

    assert await change(client, 'message-trash', key, [msg.id]) == 1
    assert await change(client, 'forget', key, [msg.id]) == 1
    assert await change(client, 'message-trash/restore', key, [msg.id]) == 0
    assert not await agent._save_history(msg.model_copy(update={'id': 'purged-replay'}), 'user')
    marker = await agent.db.query_one('SELECT snapshot FROM message_trash WHERE id=?', (msg.id,))
    assert marker == {'snapshot': None}


async def test_restore_during_generation_suppresses_outbound_reply(trash_panel, monkeypatch):
    agent, adapter, client = trash_panel
    msg = inbound()
    key = msg.channel.key()
    await agent._save_history(msg, 'user')

    async def generate(current, person, on_part):
        assert await change(client, 'message-trash', key, [current.id]) == 1
        assert await change(client, 'message-trash/restore', key, [current.id]) == 1
        await on_part('withdrawn reply')
        return AgentResult(text='withdrawn reply')

    monkeypatch.setattr(agent, '_generate_reply', generate)
    monkeypatch.setattr(agent, '_safe_compact', AsyncMock())
    await agent._reply_inner(msg, SimpleNamespace(id='sender'), 0, [], False)
    adapter.send.assert_not_awaited()
    assert await agent.db.query("SELECT id FROM messages WHERE role='assistant'") == []


async def test_compaction_cannot_publish_a_withdrawn_source(trash_panel, monkeypatch):
    agent, _, client = trash_panel
    channel = inbound().channel.key()
    await agent.db.execute_many('INSERT INTO messages(id,channel_key,role,content,ts) VALUES(?,?,?,?,?)', [
        ('old-user', channel, 'user', 'Old question', 1),
        ('old-assistant', channel, 'assistant', 'Old answer', 2),
    ])

    async def summarize(*args, **kwargs):
        assert await change(client, 'message-trash', channel, ['old-user']) == 1
        assert await change(client, 'message-trash/restore', channel, ['old-user']) == 1
        return '{"summary":"Old question"}'

    monkeypatch.setattr(agent.llm, 'chat', summarize, raising=False)
    assert await agent._compact_history_locked(channel, 1) == 0
    assert await agent._get_compacted(channel) is None


async def test_migration_moves_snapshots_and_permanent_markers(trash_panel):
    agent, _, client = trash_panel
    old_channel = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id='10001')
    new_channel = inbound().channel
    old_key, new_key = old_channel.key(), new_channel.key()
    recoverable = inbound().model_copy(update={'platform': old_channel.platform, 'channel': old_channel})
    forgotten = recoverable.model_copy(update={'id': 'forgotten', 'msg_id': 'other-platform-identifier'})
    await agent._record_channel(old_channel)
    await agent._save_history(recoverable, 'user')
    await agent._save_history(forgotten, 'user')
    assert await change(client, 'message-trash', old_key, [recoverable.id]) == 1
    assert await change(client, 'forget', old_key, [forgotten.id]) == 1

    assert migrate_channel(['--db', str(agent.db.path), '--old', old_key, '--new', new_key, '--apply']) == 0
    assert (await client.get('/api/message-trash', params={'channel_key': old_key})).json()['items'] == []
    items = (await client.get('/api/message-trash', params={'channel_key': new_key})).json()['items']
    assert [item['id'] for item in items] == [recoverable.id]
    assert await change(client, 'message-trash/restore', new_key, [recoverable.id, forgotten.id]) == 1
    for original in (recoverable, forgotten):
        replay = original.model_copy(update={'id': 'replayed', 'platform': new_channel.platform, 'channel': new_channel})
        assert not await agent._save_history(replay, 'user')
