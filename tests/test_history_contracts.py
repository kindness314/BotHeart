from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from botheart.config import Settings, settings
from botheart.web import WebDeps, create_web_app
from test_conversation_repairs import conversation, inbound


@pytest.fixture
async def history_panel(conversation):
    agent, _ = conversation
    config = Settings(admin_token='history-contract-fixture', _env_file=None)
    app = create_web_app(WebDeps(db=agent.db, llm=None, memory=None, settings=config, orchestrator=agent))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test',
                           headers={'Authorization': f'Bearer {config.admin_token}'}) as client:
        yield agent, client


async def test_history_pages_through_equal_timestamps(history_panel):
    agent, client = history_panel
    channel = inbound().channel.key()
    await agent.db.execute_many('INSERT INTO messages(id,channel_key,role,content,ts) VALUES(?,?,?,?,?)',
                                [(f'row-{i:02}', channel, 'user', '原文', 100) for i in range(51)])
    query = {'channel_key': channel, 'limit': 50}
    first = (await client.get('/api/messages', params=query)).json()
    assert first['has_more'] and len(first['items']) == 50
    last = first['items'][-1]
    second = (await client.get('/api/messages', params={**query, 'before_ts': last['ts'], 'before_id': last['id']})).json()
    assert [row['id'] for row in second['items']] == ['row-00']
    assert not second['has_more']
    legacy = (await client.get('/api/messages', params={**query, 'before_ts': last['ts']})).json()
    assert legacy['items'] == []


async def test_compaction_rejects_stale_preview_with_same_blocked_count(history_panel, monkeypatch):
    agent, client = history_panel
    monkeypatch.setattr(settings, 'history_turns', 2)
    monkeypatch.setattr(settings, 'history_compaction_batch', 2)
    chat = AsyncMock(return_value='{"summary":"整理完成","key_messages":[]}')
    monkeypatch.setattr(agent.llm, 'chat', chat, raising=False)
    channel = inbound().channel.key()
    await agent.db.execute_many('INSERT INTO messages(id,channel_key,role,content,ts) VALUES(?,?,?,?,?)',
                                [(f'row-{i}', channel, 'user', '原文', i) for i in range(6)])
    await agent.db.execute_many('INSERT INTO compaction_attempt_sources(channel_key,message_id) VALUES(?,?)',
                                [(channel, 'row-0'), (channel, 'row-1')])
    endpoint = '/api/history/compaction/recovery'
    body = {'channel_key': channel}
    first = (await client.post(endpoint, json=body)).json()
    assert first['blocked'] == 2

    await agent.db.execute("UPDATE messages SET archived=1 WHERE id='row-0'")
    await agent.db.execute('INSERT INTO compaction_attempt_sources(channel_key,message_id) VALUES(?,?)',
                           (channel, 'row-2'))
    legacy = await client.post(endpoint, json={**body, 'expected_blocked': 2})
    assert legacy.status_code == 409
    updated = (await client.post(endpoint, json=body)).json()
    assert updated['blocked'] == first['blocked']
    rejected = await client.post(endpoint, json={**body, 'preview_token': first['preview_token']})
    assert rejected.status_code == 409
    chat.assert_not_awaited()

    confirmed = await client.post(endpoint, json={**body, 'preview_token': updated['preview_token']})
    assert confirmed.status_code == 200
    assert confirmed.json()['archived'] == 2
    chat.assert_awaited_once()
    repeated = await client.post(endpoint, json={**body, 'preview_token': updated['preview_token']})
    assert repeated.status_code == 409
    chat.assert_awaited_once()


async def test_compaction_preview_reports_oversized_prefix_without_a_model_call(history_panel, monkeypatch):
    agent, client = history_panel
    monkeypatch.setattr(settings, 'history_turns', 1)
    chat = AsyncMock()
    monkeypatch.setattr(agent.llm, 'chat', chat, raising=False)
    channel = inbound().channel.key()
    await agent.db.execute_many('INSERT INTO messages(id,channel_key,role,content,ts) VALUES(?,?,?,?,?)', [
        ('oversized', channel, 'user', '长' * 24001, 1),
        ('later', channel, 'user', '后续', 2),
    ])
    endpoint = '/api/history/compaction/recovery'
    body = {'channel_key': channel}
    preview = (await client.post(endpoint, json=body)).json()
    assert preview['blocked'] == 0 and preview['oversized'] is True
    rejected = await client.post(endpoint, json={**body, 'preview_token': preview['preview_token']})
    assert rejected.status_code == 409
    chat.assert_not_awaited()
    assert await agent.db.query('SELECT archived FROM messages') == [{'archived': 0}, {'archived': 0}]


async def test_compaction_consumes_preview_even_when_model_returns_no_summary(history_panel, monkeypatch):
    agent, client = history_panel
    monkeypatch.setattr(settings, 'history_turns', 1)
    chat = AsyncMock(return_value='')
    monkeypatch.setattr(agent.llm, 'chat', chat, raising=False)
    channel = inbound().channel.key()
    await agent.db.execute_many('INSERT INTO messages(id,channel_key,role,content,ts) VALUES(?,?,?,?,?)', [
        ('attempted', channel, 'user', '已尝试', 1),
        ('later', channel, 'user', '后续', 2),
    ])
    await agent.db.execute('INSERT INTO compaction_attempt_sources(channel_key,message_id) VALUES(?,?)',
                           (channel, 'attempted'))
    endpoint = '/api/history/compaction/recovery'
    body = {'channel_key': channel}
    preview = (await client.post(endpoint, json=body)).json()
    await agent.db.kv_set('compacted:' + channel, '{"summary":"已更新的旧摘要"}')
    stale = await client.post(endpoint, json={**body, 'preview_token': preview['preview_token']})
    assert stale.status_code == 409
    chat.assert_not_awaited()

    updated = (await client.post(endpoint, json=body)).json()
    confirmation = {**body, 'preview_token': updated['preview_token']}
    assert (await client.post(endpoint, json=confirmation)).status_code == 409
    chat.assert_awaited_once()
    assert (await client.post(endpoint, json=confirmation)).status_code == 409
    chat.assert_awaited_once()
    assert (await client.post(endpoint, json=body)).json()['preview_token'] != updated['preview_token']
