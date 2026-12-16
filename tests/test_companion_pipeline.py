import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from botheart.adapters.base import Adapter, AdapterRegistry
from botheart.agent.emotion import EmotionEngine
from botheart.agent.orchestrator import AgentOrchestrator
from botheart.agent.persona import PersonaManager
from botheart.config import settings
from botheart.core.approval import ApprovalService
from botheart.core.bus import EventBus
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.core.scheduler import SchedulerService
from botheart.identity import IdentityResolver
from botheart.identity.companion import CompanionDevices, prune_companion_receipts
from botheart.memory import MemoryConsolidator, MemoryRecallService, MemoryStore, VectorStore
from botheart.plugins import PluginContext, PluginLoader
from botheart.sandbox import SandboxManager
from botheart.schemas.message import ChatChannel, ChatMessage, ChannelType, OutgoingMessage, Platform, PlatformProfile
from botheart.web.companion import companion_router


class ContextLLM(LLMClient):
    def __init__(self):
        super().__init__('http://stub/v1', 'sk-stub', mock=False)
        self.requests = []

    async def stream_chat_with_tools(self, messages, tools=None, **kwargs):
        self.requests.append(messages)
        yield ('content', '自然回复')

    async def stream_chat(self, messages, **kwargs):
        self.requests.append(messages)
        yield '自然回复'

    async def chat(self, messages, **kwargs):
        return '自然回复'


class RecordingQQ(Adapter):
    platform = Platform.QQBOT

    def __init__(self, bus):
        super().__init__(bus)
        self.sent = []

    async def start(self):
        pass

    async def stop(self):
        pass

    async def send(self, channel, segments):
        self.sent.append((channel, segments))
        return OutgoingMessage(channel=channel, segments=segments, group_msg_id=f'test-{len(self.sent)}')

    async def proactive_allowed(self, channel):
        return True

    async def send_proactive(self, channel, segments):
        return await self.send(channel, segments)

    async def get_profile(self):
        return PlatformProfile(platform=Platform.QQBOT, bot_id='test', bot_name='BotHeart', connected=True)


@pytest.fixture
async def pipeline(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    db = DB(tmp_path / 'companion-pipeline.db')
    await db.init()
    try:
        bus = EventBus()
        llm = ContextLLM()
        adapters = AdapterRegistry()
        qq = RecordingQQ(bus)
        adapters.register(qq)
        vector = VectorStore('test_col', 'http://127.0.0.1:1', embed_fn=lambda texts: None)
        store = MemoryStore(db, vector)
        approval = ApprovalService(db, bus)
        scheduler = SchedulerService(db, adapters)
        plugins = PluginLoader(db, lambda: PluginContext(
            bus=bus, db=db, llm=llm, adapters=adapters, memory_store=store, approval=approval,
            scheduler=scheduler,
        ))
        await plugins.load_all()
        orch = AgentOrchestrator(
            bus=bus, db=db, llm=llm, persona_mgr=PersonaManager(tmp_path / 'persona.yaml'),
            emotion=EmotionEngine(), memory_store=store, recall_svc=MemoryRecallService(db, store, vector),
            consolidator=MemoryConsolidator(db, store, llm), plugins=plugins,
            sandbox=SandboxManager(enabled=False, image='', pool_size=0, timeout=30),
            identity=IdentityResolver(db), adapters=adapters, approval=approval,
        )
        await orch.start()
        yield db, orch, llm, qq
        await orch.stop()
    finally:
        await db.close()


async def test_companion_reuses_qq_identity_and_note_in_model_context(pipeline):
    db, orch, llm, qq = pipeline
    owner = await orch.identity.resolve(Platform.QQBOT, 'owner', '本人')
    await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner'")
    qq_channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    source = ChatMessage(platform=Platform.QQBOT, channel=qq_channel, sender_id='owner', sender_name='本人',
                         raw_text='把伞放在暗绿色书架上')
    await orch._save_history(source, 'user')
    await orch.autobiography.write(owner.id, qq_channel.key(), 'fact', source.raw_text, ['message:' + source.id])
    devices = CompanionDevices(db)
    app = FastAPI()
    app.include_router(companion_router(db, orch))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://example.invalid') as client:
        pair = await client.post('/companion/v1/pair', json={'code': await devices.issue('qqbot', 'owner')})
        headers = {'Authorization': 'Bearer ' + pair.json()['token']}
        reply = await client.post('/companion/v1/chat', headers=headers, json={'text': '我的伞在哪？'})
        assert reply.status_code == 200 and reply.json()['reply'] == '自然回复'
        context = llm.requests[0]
        assert any('暗绿色书架' in row['content'] for row in context if row['role'] == 'system')
        assert [row['content'] for row in context if row['role'] == 'user'] == ['我的伞在哪？']
        history = await client.get('/companion/v1/messages', headers=headers)
        assert [row['role'] for row in history.json()['messages']] == ['user', 'assistant']
        assert not qq.sent


async def test_companion_file_reaches_model_and_history(pipeline):
    from base64 import b64encode
    from uuid import uuid4
    from botheart.web.body_limits import BodyLimit

    db, orch, llm, _ = pipeline
    await orch.identity.resolve(Platform.QQBOT, 'owner', '本人')
    await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner'")
    app = FastAPI()
    app.add_middleware(BodyLimit, admin_token=lambda: '')
    app.include_router(companion_router(db, orch))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://example.invalid') as client:
        root = '/companion/v1'
        pair = await client.post(root + '/pair', json={'code': await CompanionDevices(db).issue('qqbot', 'owner')})
        client.headers['Authorization'] = 'Bearer ' + pair.json()['token']
        marker = '特殊样本编号 70789'
        data = (marker + '\n' + '附录\n' * 10000).encode()
        upload = await client.post(root + '/attachments', json={
            'name': '本地样本.txt', 'mime': 'text/plain', 'data': b64encode(data).decode(),
        })
        assert upload.status_code == 200, upload.text
        item = upload.json()
        sent = await client.post(root + '/chat', json={
            'request_id': str(uuid4()), 'attachments': [item['id']], 'text': '样本编号是多少？',
        })
        assert sent.status_code == 200, sent.text
        assert any(marker in row['content'] for row in llm.requests[-1] if row['role'] == 'user')
        history = (await client.get(root + '/messages')).json()['messages']
        assert history[0]['content'] == '样本编号是多少？' and history[0]['attachments'] == [item]
        download = await client.get(root + '/attachments/' + item['id'])
        assert download.json()['data'] == b64encode(data).decode()
        assert (await db.query_one('SELECT message_id FROM companion_attachments WHERE id=?', (item['id'],)))['message_id']


async def test_companion_resume_after_midnight_sends_distinct_current_and_history_times(pipeline, monkeypatch):
    from botheart.agent import orchestrator

    _, orch, llm, _ = pipeline
    owner = await orch.identity.resolve(Platform.QQBOT, 'owner', '本人')
    channel = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id='phone')
    overnight = datetime(2026, 11, 20, 23, 52)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 21, 0, 52)

    monkeypatch.setattr(orchestrator, 'datetime', Clock)
    msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='phone',
                      sender_name='本人', raw_text='明天下午有课', timestamp=overnight.timestamp())
    await orch._save_history(msg, 'user')
    assert await orch.handle_companion(channel, owner.id, '是今天还是明天？') == '自然回复'
    req = llm.requests[-1]
    sys_text = "\n".join(m["content"] for m in req if m["role"] == "system")
    non_sys = [m for m in req if m["role"] != "system"]
    assert '2026-11-21T00:52' in sys_text
    assert '2026-11-20T23:52' in sys_text
    assert non_sys == [
        {'role': 'user', 'content': '明天下午有课'},
        {'role': 'user', 'content': '是今天还是明天？'},
    ]


async def test_proactive_contact_carries_the_time_of_past_dialogue(pipeline, monkeypatch):
    db, orch, llm, _ = pipeline
    owner = await orch.identity.resolve(Platform.QQBOT, 'owner', '本人')
    await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner'")
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await db.kv_set(channel.key(), '0')
    old = datetime(2026, 11, 20, 23, 52)
    msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner',
                      sender_name='本人', raw_text='我可能一点再睡', timestamp=old.timestamp())
    await orch._save_history(msg, 'user')
    requests = []

    async def capture(messages, **kwargs):
        requests.append(messages)
        return '{"contact":false}'

    monkeypatch.setattr(llm, 'chat', capture)
    assert not await orch.proactive_message(owner, channel)
    data = json.loads(requests[0][-1]['content'].split('\n', 1)[1])
    assert data['recent_dialogue'][0] == {
        'role': 'user', 'content': '我可能一点再睡',
        'sent_at': old.astimezone().isoformat(timespec='minutes'),
    }


async def test_confirmed_proactive_contact_records_origin(pipeline, monkeypatch):
    db, orch, llm, qq = pipeline
    owner = await orch.identity.resolve(Platform.QQBOT, 'owner', '本人')
    await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner'")
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await db.kv_set(channel.key(), '0')
    await orch._save_history(ChatMessage(platform=channel.platform, channel=channel, sender_id='owner',
                                         sender_name='本人', raw_text='约好稍后核对'), 'user')

    async def decide(*args, **kwargs):
        return '{"contact":true,"reason":"约定核对","text":"我们来核对约定。"}'

    monkeypatch.setattr(llm, 'chat', decide)
    assert await orch.proactive_message(owner, channel)
    assert len(qq.sent) == 1
    row = await db.query_one("SELECT origin,plugin_derived,platform_msg_id FROM messages WHERE channel_key=? AND role='assistant'", (channel.key(),))
    assert row == {'origin': 'proactive', 'plugin_derived': 1, 'platform_msg_id': 'test-1'}


async def test_companion_recovers_delivery_when_reply_generation_fails(pipeline, monkeypatch):
    db, orch, _, _ = pipeline
    await orch.identity.resolve(Platform.QQBOT, 'owner', '本人')
    await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner'")
    devices = CompanionDevices(db)
    token = await devices.redeem(await devices.issue('qqbot', 'owner'))
    request_id = 'ad24a62e-943a-4c0f-9da8-43dfbb298d34'
    headers = {'Authorization': 'Bearer ' + token, 'X-BotHeart-Request-Id': request_id}
    body = {'text': '收到就好', 'request_id': request_id}

    async def fail_reply(*args):
        raise BlockingIOError('interrupted after user history commit')

    monkeypatch.setattr(orch, '_generate_reply', fail_reply)
    app = FastAPI()
    app.include_router(companion_router(db, orch))
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url='https://example.invalid') as client:
        response = await client.post('/companion/v1/chat', headers=headers, json=body)
        assert response.status_code == 200
        assert response.json() == {'receipt': {'request_id': request_id, 'status': 'accepted'}}
        history = (await client.get('/companion/v1/messages', headers=headers)).json()
        assert history['receipt'] == {'request_id': request_id, 'status': 'accepted'}
        assert [(row['role'], row['content']) for row in history['messages']] == [('user', '收到就好')]
        assert await db.query_one("SELECT platform_msg_id FROM messages WHERE role='user'") == {'platform_msg_id': request_id}
        assert (await client.post('/companion/v1/chat', headers=headers, json=body)).json() == {
            'receipt': {'request_id': request_id, 'status': 'accepted'},
        }

        async with orch._channel_locks[next(iter(orch._channel_locks))]:
            blocked = '81f202dd-150c-49e3-81a0-cbe34129ced9'
            response = await client.post('/companion/v1/chat', headers=headers, json={**body, 'request_id': blocked})
            assert response.json()['receipt'] == {'request_id': blocked, 'status': 'rejected'}
            assert (await client.post('/companion/v1/chat', headers=headers, json={'text': '旧版消息'})).status_code == 429
        history = (await client.get('/companion/v1/messages', headers={**headers, 'X-BotHeart-Request-Id': blocked})).json()
        assert history['receipt'] == {'request_id': blocked, 'status': 'rejected'}
        assert (await client.post('/companion/v1/chat', headers=headers, json={**body, 'request_id': blocked})).json() == {
            'receipt': {'request_id': blocked, 'status': 'rejected'},
        }
        assert len(history['messages']) == 1


async def test_only_configured_qq_private_owner_can_queue_study(pipeline, monkeypatch):
    from botheart.ysu import study

    db, orch, _, qq = pipeline
    monkeypatch.setattr(settings, 'ysu_owner_channel', 'qqbot:private:owner')
    await orch.identity.resolve(Platform.QQBOT, 'owner', '本人')
    await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner'")
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await db.kv_set(channel.key(), '0')

    async def lookup():
        return [study.ExamSlot('离散数学', '2099-11-26', '09:00', None)]

    monkeypatch.setattr(study, 'query_exam_slots', lookup)
    message = ChatMessage(platform=Platform.QQBOT, channel=channel, sender_id='owner', sender_name='本人',
                          raw_text='我要复习', msg_id='qq-study-1')
    await orch.handle_message(message.model_copy(update={
        'id': 'forged-study', 'sender_id': 'other', 'msg_id': 'qq-study-forged',
    }))
    assert (await db.query_one('SELECT COUNT(*) AS n FROM study_tasks'))['n'] == 0
    await orch.handle_message(message)
    await orch.handle_message(message)
    last_reply = qq.sent[-1][1][0].data['text']
    assert '手机尚未开始监测' in last_reply
    assert (await db.query_one('SELECT COUNT(*) AS n FROM study_tasks'))['n'] == 1

    devices = CompanionDevices(db)
    token = await devices.redeem(await devices.issue('qqbot', 'owner'))
    app = FastAPI()
    app.include_router(companion_router(db, orch))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://example.invalid') as client:
        headers = {'Authorization': 'Bearer ' + token}
        task = (await client.get('/companion/v1/study', headers=headers)).json()['study']
        assert task == {'id': task['id'], 'subject': '离散数学', 'source': 'qq',
                        'status': 'pending', 'ends_at': 4099338000000}


@pytest.mark.parametrize('mode', ['legacy', 'receipt', 'attachment'])
async def test_create_app_routes_companion_chat(pipeline, monkeypatch, mode):
    from base64 import b64encode
    from uuid import uuid4

    from botheart import main

    db, orch, llm, _ = pipeline
    monkeypatch.setattr(settings, 'max_message_chars', 3500)
    await orch.identity.resolve(Platform.QQBOT, 'owner', '本人')
    await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner'")
    context = main.AppContext()
    context.db = db
    monkeypatch.setattr(main, 'AppContext', lambda: context)

    async def build(ctx):
        ctx.orchestrator = orch

    async def teardown(ctx):
        ctx.orchestrator = None

    monkeypatch.setattr(main, '_build', build)
    monkeypatch.setattr(main, '_teardown', teardown)
    app = main.create_app()
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url='https://example.invalid'
    ) as client:
        code = await CompanionDevices(db).issue('qqbot', 'owner')
        pair = await client.post('/companion/v1/pair', json={'code': code})
        assert pair.status_code == 200
        client.headers['Authorization'] = 'Bearer ' + pair.json()['token']
        assert pair.json()['chat_identity']
        text = '🐱' * 3490 + '尾部保留'
        body = {'text': text}
        if mode != 'legacy':
            body['request_id'] = str(uuid4())
        if mode == 'attachment':
            item = (await client.post('/companion/v1/attachments', json={
                'name': 'notes.txt', 'mime': 'text/plain', 'data': b64encode(b'actual entry attachment').decode(),
            })).json()
            body['attachments'] = [item['id']]
        assert (await client.post('/companion/v1/chat', json={**body, 'text': text + '越' * 10})).status_code == 422
        reply = await client.post('/companion/v1/chat', json=body)
        assert reply.status_code == 200
        assert reply.json()['reply'] == '自然回复'
        headers = {} if mode == 'legacy' else {'X-BotHeart-Request-Id': body['request_id']}
        history = (await client.get('/companion/v1/messages', headers=headers)).json()
        assert history['chat_identity'] == pair.json()['chat_identity']
        assert history['max_text_chars'] == 3500
        assert history['messages'][0]['content'] == text
        assert any(text in row['content'] for row in llm.requests[-1] if row['role'] == 'user')
        if mode != 'legacy':
            assert history['receipt'] == {'request_id': body['request_id'], 'status': 'completed'}
            await db.execute('UPDATE companion_receipts SET created_at=1 WHERE request_id=?', (body['request_id'],))
            await prune_companion_receipts(db)
            recovered = (await client.get('/companion/v1/messages', headers=headers)).json()
            assert recovered['receipt'] == {'request_id': body['request_id'], 'status': 'accepted'}
            count = len(llm.requests)
            assert (await client.post('/companion/v1/chat', json=body)).status_code == 409
            assert len(llm.requests) == count
        if mode == 'attachment':
            assert history['messages'][0]['attachments'] == [item]
            assert any('actual entry attachment' in row['content'] for row in llm.requests[-1] if row['role'] == 'user')


async def test_delivered_reminder_is_visible_in_conversation(pipeline):
    import time

    from botheart.core.scheduler import SchedulerService

    db, orch, llm, _ = pipeline
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await db.kv_set(channel.key(), '0')
    scheduler = SchedulerService(db, orch.adapters)
    await scheduler.add_once(channel.key(), time.time() - 1, '交课程报告', '本人')
    await scheduler._fire_due()
    await scheduler._fire_due()
    history = await orch._load_history(channel.key())
    assert [turn.content for turn in history] == ['⏰ 提醒：交课程报告']
    row = await db.query_one('SELECT plugin_derived, origin FROM messages WHERE channel_key=?', (channel.key(),))
    assert (row['plugin_derived'], row['origin']) == (1, 'reminder')
    await orch.handle_message(ChatMessage(platform=channel.platform, channel=channel, sender_id='owner',
                                         sender_name='本人', raw_text='你刚才提醒了什么？'))
    assert any(turn['role'] == 'assistant' and '定时提醒' in turn['content'] and '交课程报告' in turn['content']
               for turn in llm.requests[-1])


async def test_approved_tool_result_is_visible_in_conversation(pipeline):
    db, orch, _, _ = pipeline
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await db.kv_set(channel.key(), '0')
    await orch.approval.request('calculate', {'expression': '21*2'}, channel, 'owner', '本人')
    item, = await orch.approval.list('pending')
    assert await orch.approval.decide(item['id'], 'approve', 'owner')
    history = await orch._load_history(channel.key())
    assert len(history) == 1 and '42' in history[0].content
    row = await db.query_one('SELECT plugin_derived, origin FROM messages WHERE channel_key=?', (channel.key(),))
    assert (row['plugin_derived'], row['origin']) == (1, 'approval')


async def test_confirmed_task_image_leaves_a_readable_history_entry(pipeline, monkeypatch):
    from botheart.plugins.builtin.tasks import _send_task_image

    db, orch, _, _ = pipeline
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    context = PluginContext(bus=orch.bus, db=db, llm=None, adapters=orch.adapters, memory_store=None)
    context.msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner', sender_name='本人')
    monkeypatch.setattr('botheart.tasks.image.render_task_group', lambda *_a, **_kw: b'fixture-image')
    assert await _send_task_image(context, {}, [{}]) is None
    history = await orch._load_history(channel.key())
    assert [turn.content for turn in history] == ['〔已发送任务板图片，本图 1 项任务〕']
    row = await db.query_one('SELECT origin, segments_json FROM messages WHERE channel_key=?', (channel.key(),))
    assert row['origin'] == 'plugin' and 'base64' not in row['segments_json']


async def test_reminder_retries_only_before_the_first_send_attempt(pipeline):
    import time

    from botheart.core.scheduler import SchedulerService

    db, orch, _, qq = pipeline
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    scheduler = SchedulerService(db, orch.adapters)
    await scheduler.add_once(channel.key(), time.time() - 1, '带上雨伞', '本人')
    await scheduler._fire_due()
    assert not qq.sent
    await db.kv_set(channel.key(), '0')
    await scheduler._fire_due()
    await scheduler._fire_due()
    assert len(qq.sent) == 1
    assert (await db.query_one('SELECT state FROM reminder_deliveries'))['state'] == 'sent'


async def test_compaction_can_retry_same_input_after_explicit_recovery(pipeline):
    from types import SimpleNamespace

    db, orch, _, _ = pipeline
    channel_key = 'qqbot:private:owner'
    for i in range(4):
        await db.execute(
            'INSERT INTO messages(id, channel_key, role, content, ts) VALUES (?,?,?,?,?)',
            (f'fixture-{i}', channel_key, 'user' if i % 2 == 0 else 'assistant', '测试原文', i + 1),
        )
    responses = iter(('', '{"summary":"经过确认的摘要","key_messages":[]}'))

    async def chat(*_args, **_kwargs):
        return next(responses)

    orch.llm = SimpleNamespace(mock=False, chat=chat)
    assert await orch._compact_history_locked(channel_key, 2) == 0
    assert await orch._compact_history_locked(channel_key, 2, retry=True) == 4
    assert (await db.query_one('SELECT COUNT(*) AS n FROM messages'))['n'] == 4
    assert (await db.query_one('SELECT COUNT(*) AS n FROM messages WHERE archived=1'))['n'] == 4


async def test_compaction_accepts_a_single_large_complete_turn(pipeline):
    from types import SimpleNamespace

    db, orch, _, _ = pipeline
    channel_key = 'qqbot:private:owner'
    messages = [('user', '长问题' * 1200), ('assistant', '长回答' * 1200), ('user', '下一条')]
    for index, (role, content) in enumerate(messages):
        await db.execute('INSERT INTO messages(id, channel_key, role, content, ts) VALUES (?,?,?,?,?)',
                         (f'large-{index}', channel_key, role, content, index + 1))

    async def chat(*_args, **_kwargs):
        return '{"summary":"已概括对话","key_messages":[]}'

    orch.llm = SimpleNamespace(mock=False, chat=chat)
    current = await db.query_one("SELECT ts, rowid FROM messages WHERE id='large-2'")
    assert await orch._compact_history_locked(channel_key, 2, current=current) == 2
    rows = await db.query('SELECT role, content, archived FROM messages ORDER BY ts')
    assert [(row['role'], row['content']) for row in rows] == messages
    assert [row['archived'] for row in rows] == [1, 1, 0]


async def test_unknown_reminder_can_be_rescheduled_manually_once(pipeline):
    import time

    from botheart.core.scheduler import SchedulerService

    db, orch, _, qq = pipeline
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await db.kv_set(channel.key(), '0')
    scheduler = SchedulerService(db, orch.adapters)
    original = await scheduler.add_once(channel.key(), time.time() - 1, '测试补发', '本人')
    original_send = qq.send

    async def uncertain(target, segments):
        await original_send(target, segments)
        return OutgoingMessage(channel=target, segments=[])

    qq.send = uncertain
    await scheduler._fire_due()
    await scheduler._fire_due()
    assert len(qq.sent) == 1
    assert (await db.query_one('SELECT status FROM scheduled_tasks WHERE id=?', (original,)))['status'] == 'done'
    qq.send = original_send
    assert await scheduler.reschedule_unknown_once(channel.key(), original, '本人')
    assert not await scheduler.reschedule_unknown_once(channel.key(), original, '本人')
    await scheduler._fire_due()
    assert len(qq.sent) == 2


@pytest.mark.parametrize('status', ['rejected', 'timeout'])
async def test_unexecuted_approval_notifies_original_conversation(pipeline, status):
    import re
    import time

    db, orch, _, qq = pipeline
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await db.kv_set(channel.key(), '0')
    result = await orch.approval.request('calculate', {'expression': '1+2'}, channel, 'member', '成员')
    approval_id = re.search(r'ap_[a-f0-9]+', result).group()
    qq.sent.clear()
    if status == 'rejected':
        assert await orch.approval.decide(approval_id, 'reject', 'owner')
    else:
        await db.execute('UPDATE approvals SET created_at=? WHERE id=?', (time.time() - 86400, approval_id))
        await orch.approval.list()
    assert len(qq.sent) == 1 and qq.sent[0][0].key() == channel.key()
    assert '未执行' in (await orch._load_history(channel.key()))[-1].content


async def test_companion_approved_tool_result_is_visible_in_messages(pipeline):
    import re

    db, orch, _, qq = pipeline
    await orch.identity.resolve(Platform.QQBOT, 'owner', '本人')
    await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner'")
    devices = CompanionDevices(db)
    token = await devices.redeem(await devices.issue('qqbot', 'owner'))
    device = await devices.authenticate(token)
    channel = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE,
                          channel_id=device['channel_id'])
    request = await orch.approval.request(
        'calculate', {'expression': '21*2'}, channel, channel.channel_id, '本人',
        companion_origin={'device_id': device['id'], 'paired_platform': device['platform'], 'paired_account': device['account']},
    )
    approval_id = re.search(r'ap_[a-f0-9]+', request).group()
    qq.sent.clear()
    assert await orch.approval.decide(approval_id, 'approve', 'owner')
    app = FastAPI()
    app.include_router(companion_router(db, orch))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://example.invalid') as client:
        response = await client.get('/companion/v1/messages', headers={'Authorization': 'Bearer ' + token})
    assert response.status_code == 200
    messages = response.json()['messages']
    assert len(messages) == 1 and messages[0]['role'] == 'assistant' and '42' in messages[0]['content']
    assert not qq.sent


async def test_event_bus_keeps_slow_and_fast_channels_independent(pipeline, monkeypatch):
    import asyncio

    from botheart.core.bus import EVENT_MESSAGE_RECEIVED
    from botheart.schemas.message import text_segment

    db, orch, _, qq = pipeline
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    fast_replied = asyncio.Event()
    generate = orch._generate_reply
    send = qq.send

    async def generate_with_delay(msg, person, **kwargs):
        if msg.channel.channel_id == 'slow':
            slow_started.set()
            await release_slow.wait()
        return await generate(msg, person, **kwargs)

    async def observe_send(channel, segments):
        result = await send(channel, segments)
        if channel.channel_id == 'fast':
            fast_replied.set()
        return result

    monkeypatch.setattr(orch, '_generate_reply', generate_with_delay)
    monkeypatch.setattr(qq, 'send', observe_send)
    messages = []
    for name in ('slow', 'fast'):
        channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id=name)
        await db.kv_set(channel.key(), '0')
        messages.append(ChatMessage(platform=channel.platform, channel=channel, sender_id=name,
                                    sender_name=name, raw_text='你好', segments=[text_segment('你好')]))
    try:
        async with asyncio.timeout(3):
            await orch.bus.emit(EVENT_MESSAGE_RECEIVED, messages[0])
            await slow_started.wait()
            await orch.bus.emit(EVENT_MESSAGE_RECEIVED, messages[1])
            await fast_replied.wait()
            assert [channel.channel_id for channel, _ in qq.sent] == ['fast']
    finally:
        release_slow.set()


@pytest.mark.parametrize('payload', ['{"expression":', '[]', '{"expression": NaN}'])
async def test_invalid_tool_arguments_do_not_enter_execution(pipeline, monkeypatch, payload):
    _, orch, _, _ = pipeline
    calls = []

    async def invoke(*args, **kwargs):
        calls.append(args)
        return '已调用'

    monkeypatch.setattr(orch.plugins, 'invoke_tool', invoke)
    assert await orch._exec_tool('calculate', payload) == '工具参数必须是 JSON 对象'
    assert not calls


async def test_poke_respects_private_policy_and_does_not_offer_tools(pipeline, monkeypatch):
    db, orch, llm, qq = pipeline
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='poke')
    await db.kv_set(channel.key(), '0')
    msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='poke', sender_name='测试', trigger='poke')
    monkeypatch.setattr(settings, 'private_policy', 'none')
    await orch.handle_message(msg)
    assert not qq.sent
    monkeypatch.setattr(settings, 'private_policy', 'all')

    async def unexpected_tools(*args, **kwargs):
        pytest.fail('戳一戳不应提供工具')
        yield

    monkeypatch.setattr(llm, 'stream_chat_with_tools', unexpected_tools)
    await orch.handle_message(msg.model_copy(update={'id': 'poke-one'}))
    await orch.handle_message(msg.model_copy(update={'id': 'poke-two'}))
    assert len(qq.sent) == 1
    assert len(await db.query("SELECT id FROM messages WHERE role='user' AND channel_key=?", (channel.key(),))) == 3


async def test_confirmed_sandbox_attachment_enters_history_without_binary(pipeline):
    db, orch, _, _ = pipeline
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='files')
    status = await orch._send_sandbox_files(channel, [
        {'name': 'plot.png', 'mime': 'image/png', 'b64': 'YWJj'},
        {'name': 'report.txt', 'mime': 'text/plain', 'b64': 'YWJj'},
    ])
    assert status.splitlines() == ['plot.png：平台已确认发送', 'report.txt：平台未确认发送']
    assert await db.query('SELECT content,origin FROM messages WHERE channel_key=?', (channel.key(),)) == [
        {'content': '〔已发送文件：plot.png〕', 'origin': 'plugin'},
    ]


@pytest.mark.parametrize('rounds', [0, 1])
async def test_qq_never_sends_model_tool_markup_as_reply(pipeline, monkeypatch, rounds):
    db, orch, llm, qq = pipeline
    monkeypatch.setattr(settings, 'agent_tool_rounds', rounds)
    monkeypatch.setattr(settings, 'private_policy', 'all')
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await db.kv_set(channel.key(), '0')
    markup = '<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="schedule_reminder">'

    async def stream_chat(*args, **kwargs):
        yield markup[:5]
        yield markup[5:]

    async def stream_chat_with_tools(*args, **kwargs):
        yield ('content', markup)

    monkeypatch.setattr(llm, 'stream_chat', stream_chat)
    monkeypatch.setattr(llm, 'stream_chat_with_tools', stream_chat_with_tools)
    msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner',
                      sender_name='本人', raw_text='按课表重排提醒')
    await orch.handle_message(msg)
    assert len(qq.sent) == 1
    assert '请在重试前核对结果' in str(qq.sent[0][1])
    assert 'DSML' not in str(qq.sent[0][1])
    history = await db.query("SELECT content FROM messages WHERE role='assistant' AND channel_key=?", (channel.key(),))
    assert history and all('DSML' not in row['content'] for row in history)


@pytest.mark.parametrize('repeating', [False, True])
async def test_tool_budget_extends_only_while_work_progresses(pipeline, monkeypatch, repeating):
    db, orch, llm, qq = pipeline
    monkeypatch.setattr(settings, 'agent_tool_rounds', 2)
    monkeypatch.setattr(settings, 'private_policy', 'all')
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await db.kv_set(channel.key(), '0')
    executed = []
    rounds = 0

    async def calls(messages, tools, **kwargs):
        nonlocal rounds
        rounds += 1
        if rounds == 4:
            yield 'content', '数据核对完毕。'
        else:
            yield 'tool_calls', [{'id': str(rounds), 'name': 'calculate',
                                  'arguments': json.dumps({'expression': '1' if repeating else str(rounds)})}]

    async def execute(name, arguments, msg, call_id):
        executed.append(arguments)
        return json.loads(arguments)['expression']

    monkeypatch.setattr(llm, 'stream_chat_with_tools', calls)
    monkeypatch.setattr(orch, '_exec_tool', execute)
    await orch.handle_message(ChatMessage(platform=channel.platform, channel=channel, sender_id='owner',
                                          sender_name='本人', raw_text='核对数据'))
    if repeating:
        assert len(executed) == 1 and rounds < 4
        assert '自然回复' in str(qq.sent)
        assert '工具调用没有新进展' not in str(qq.sent)
    else:
        assert len(executed) == 3 and rounds == 4
        assert '数据核对完毕' in str(qq.sent)


async def test_private_agenda_chat_proposal_requires_owner_confirmation(pipeline, monkeypatch):
    db, orch, llm, qq = pipeline
    monkeypatch.setattr(settings, 'private_policy', 'all')
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await db.kv_set(channel.key(), '0')
    await orch.identity.resolve(Platform.QQBOT, 'owner', '本人')
    await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='owner'")
    start = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

    async def chat(messages, tools, **kwargs):
        results = [m for m in messages if m['role'] == 'tool']
        if not results:
            yield 'tool_calls', [{'id': 'proposal', 'name': 'agenda', 'arguments': json.dumps({
                'action': 'add', 'title': '去图书馆', 'starts_at': start, 'minutes': 20,
            })}]
        else:
            code = json.loads(results[-1]['content'])['confirmation']
            yield 'content', f'要记入日程，请回复「确认日程 {code}」。'

    monkeypatch.setattr(llm, 'stream_chat_with_tools', chat)

    async def say(text):
        await orch.handle_message(ChatMessage(platform=channel.platform, channel=channel, sender_id='owner',
                                              sender_name='本人', raw_text=text))

    await say('明天可能去图书馆')
    state = json.loads(await db.kv_get(f'agenda:personal:{channel.key()}'))
    code, = state['pending']
    assert state['events'] == {} and code in str(qq.sent)
    assert await SchedulerService(db, None).list_active(channel.key()) == []
    await say(f'确认日程 {code}')
    reminders = await SchedulerService(db, None).list_active(channel.key())
    assert len(reminders) == 1 and '去图书馆' in reminders[0]['content']
    assert '已登记' in str(qq.sent[-1])


@pytest.mark.parametrize('case', ['transient', 'repeat-error', 'repeat-write'])
async def test_tool_retries_only_when_safe(pipeline, monkeypatch, case):
    db, orch, llm, qq = pipeline
    monkeypatch.setattr(settings, 'agent_tool_rounds', 6)
    monkeypatch.setattr(settings, 'private_policy', 'all')
    channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
    await db.kv_set(channel.key(), '0')
    rounds = executions = 0

    async def chat(messages, tools, **kwargs):
        nonlocal rounds
        rounds += 1
        if case == 'transient' and rounds == 3:
            yield 'content', '读取成功。'
            return
        name = 'schedule_reminder' if case == 'repeat-write' else 'calculate'
        yield 'tool_calls', [{'id': str(rounds), 'name': name, 'arguments': '{}'}]

    async def execute(name, arguments, msg, call_id):
        nonlocal executions
        executions += 1
        if case == 'repeat-write':
            return '已登记提醒（id=abcdef12）'
        if case == 'repeat-error' or executions == 1:
            return '{"error":"暂不可用"}'
        return '已取到数据'

    monkeypatch.setattr(llm, 'stream_chat_with_tools', chat)
    monkeypatch.setattr(orch, '_exec_tool', execute)
    await orch.handle_message(ChatMessage(platform=channel.platform, channel=channel, sender_id='owner',
                                          sender_name='本人', raw_text='核对日程'))
    assert executions == (1 if case == 'repeat-write' else 2)
    assert rounds == (2 if case == 'repeat-error' else 3)
    assert ('读取成功' if case == 'transient' else '没有新进展') in str(qq.sent)


async def test_companion_chat_tool_routes_to_authenticated_devices_qq_account(pipeline, monkeypatch):
    import time

    from botheart.agent.types import AgentResult

    monkeypatch.setattr(settings, 'rate_cool_down_s', 0)

    db, orch, _, qq = pipeline
    owner = await orch.identity.resolve(Platform.QQBOT, 'first-account', '本人')
    await db.execute("UPDATE bindings SET is_owner=1 WHERE platform='qqbot' AND external_id='first-account'")
    await db.execute(
        "INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','second-account',?,1)", (owner.id,),
    )
    devices = CompanionDevices(db)
    first = await devices.redeem(await devices.issue('qqbot', 'first-account'))
    second = await devices.redeem(await devices.issue('qqbot', 'second-account'))
    first_key, second_key = 'qqbot:private:first-account', 'qqbot:private:second-account'
    await db.kv_set(first_key, '0')
    await db.kv_set(second_key, '0')

    async def generate(msg, person):
        arguments = json.dumps({'content': msg.raw_text, 'delay_minutes': 1}, ensure_ascii=False)
        return AgentResult(text=await orch.plugins.invoke_tool('schedule_reminder', arguments, msg=msg), tool_calls=1)

    monkeypatch.setattr(orch, '_generate_reply', generate)
    app = FastAPI()
    app.include_router(companion_router(db, orch))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://example.invalid') as client:
        for token, content in ((first, '第一部设备的提醒'), (second, '第二部设备的提醒')):
            response = await client.post('/companion/v1/chat', headers={'Authorization': 'Bearer ' + token},
                                         json={'text': content})
            assert response.status_code == 200 and '配对的 QQ 私聊' in response.json()['reply']
    await db.execute('UPDATE scheduled_tasks SET run_at=? WHERE channel_key IN (?,?)', (time.time() - 1, first_key, second_key))
    await SchedulerService(db, orch.adapters)._fire_due()
    assert {(channel.key(), segments[0].data['text']) for channel, segments in qq.sent} == {
        (first_key, '⏰ 提醒：第一部设备的提醒'), (second_key, '⏰ 提醒：第二部设备的提醒'),
    }
    assert len(qq.sent) == 2
