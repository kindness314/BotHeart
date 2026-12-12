import asyncio
import base64
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from botheart.adapters.qqbot.adapter import QQBotAdapter
from botheart.adapters.qqbot.gateway import QQBotGateway
from botheart.adapters.qqbot import gateway as qq_gateway
from botheart.config import settings
from botheart.core.bus import EVENT_MESSAGE_RECEIVED, EventBus
from botheart.core.db import DB
from botheart.schemas.message import ChatChannel, ChannelType, Platform, Segment, SegmentType, text_segment


@pytest.fixture
async def qq_db(tmp_path):
    db = DB(tmp_path / 'qq.db')
    await db.init()
    try:
        yield db
    finally:
        await db.close()


def group_event(message_id, *, target='group', timestamp=None):
    return {
        'id': message_id, 'group_openid': target,
        'author': {'member_openid': f'member-{message_id}'}, 'content': message_id,
        'timestamp': timestamp, 'message_scene': {'ext': [f'msg_idx=idx-{message_id}']},
    }


def group_channel(target='group'):
    return ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.GROUP, channel_id=target)


def reply_to(message_id):
    return [Segment(type=SegmentType.REPLY, data={'id': message_id}), text_segment('answer')]


def sent_bodies(send):
    return [call.kwargs['body'] for call in send.await_args_list]


async def test_explicit_group_reply_uses_its_own_quota_and_index(qq_db, monkeypatch):
    adapter = QQBotAdapter(EventBus(), db=qq_db)
    adapter.gateway.connected = True
    send = AsyncMock(side_effect=[{'id': 'one'}, {'id': 'two'}, {'id': 'three'}, {'id': 'four'}])
    monkeypatch.setattr(adapter.client, 'send_message', send)
    monkeypatch.setattr(settings, 'qqbot_passive_max_group', 2)
    for message_id in ['A', 'B']:
        await adapter._on_event('GROUP_AT_MESSAGE_CREATE', group_event(message_id))
    await adapter._on_event('GROUP_AT_MESSAGE_CREATE', group_event('A', target='another-group'))
    await adapter._on_event('GROUP_MSG_REJECT', {'group_openid': 'group'})

    await adapter.send(group_channel(), reply_to('A'))
    await adapter._on_event('GROUP_AT_MESSAGE_CREATE', group_event('A'))
    await adapter.send(group_channel(), reply_to('A'))
    assert not (await adapter.send(group_channel(), reply_to('A'))).segments
    await adapter.send(group_channel(), [text_segment('ordinary')])
    await adapter.send(group_channel('another-group'), reply_to('A'))

    first, second, third, fourth = sent_bodies(send)
    assert [(body['msg_id'], body['msg_seq']) for body in (first, second, third, fourth)] == [
        ('A', 1), ('A', 2), ('B', 1), ('A', 1),
    ]
    assert first['message_reference'] == second['message_reference'] == fourth['message_reference'] == {
        'message_id': 'idx-A',
    }
    assert 'message_reference' not in third


async def test_stale_gateway_events_neither_reopen_nor_replace_passive_window(qq_db, monkeypatch):
    adapter = QQBotAdapter(EventBus(), db=qq_db)
    adapter.gateway.connected = True
    send = AsyncMock(side_effect=[{'id': 'one'}, {'id': 'two'}])
    monkeypatch.setattr(adapter.client, 'send_message', send)
    monkeypatch.setattr(adapter, '_now', lambda: 1_000_000.0)
    monkeypatch.setattr(settings, 'qqbot_passive_window_s', 30)
    for message_id, sent_at in [('current', 999_999), ('late', 999_900)]:
        timestamp = datetime.fromtimestamp(sent_at, timezone.utc).isoformat()
        await adapter._on_event('GROUP_AT_MESSAGE_CREATE', group_event(message_id, timestamp=timestamp))

    await adapter.send(group_channel(), reply_to('late'))
    await adapter.send(group_channel(), [text_segment('ordinary')])

    proactive, passive = sent_bodies(send)
    assert not {'msg_id', 'msg_seq', 'message_reference'} & proactive.keys()
    assert passive['msg_id'] == 'current'
    assert passive['msg_seq'] == 1


async def test_explicit_proactive_switch_does_not_consume_passive_quota(qq_db, monkeypatch):
    adapter = QQBotAdapter(EventBus(), db=qq_db)
    adapter.gateway.connected = True
    send = AsyncMock(side_effect=[{'id': 'passive'}, {'id': 'proactive'}, {'id': 'passive-again'}])
    monkeypatch.setattr(adapter.client, 'send_message', send)
    await adapter._on_event('GROUP_AT_MESSAGE_CREATE', group_event('A'))
    await adapter._on_event('GROUP_MSG_REJECT', {'group_openid': 'group'})
    blocked = await adapter.send_proactive(group_channel(), reply_to('A'))
    assert not blocked.segments and blocked.delivery_blocked and not blocked.delivery_offline
    send.assert_not_awaited()
    assert (await adapter.send(group_channel(), reply_to('A'))).group_msg_id == 'passive'
    await adapter._on_event('GROUP_MSG_RECEIVE', {'group_openid': 'group'})
    assert (await adapter.send_proactive(group_channel(), reply_to('A'))).group_msg_id == 'proactive'
    await adapter.send(group_channel(), reply_to('A'))

    passive, proactive, again = sent_bodies(send)
    assert passive['msg_seq'] == 1 and again['msg_seq'] == 2
    assert not {'msg_id', 'msg_seq', 'message_reference'} & proactive.keys()


async def test_sync_turn_keeps_using_A_after_B_arrives(qq_db, monkeypatch):
    bus = EventBus()
    adapter = QQBotAdapter(bus, db=qq_db)
    adapter.gateway.connected = True
    send = AsyncMock(side_effect=[{'id': 'first'}, {'id': 'second'}, {'id': 'file'}, {'id': 'outside'}])
    monkeypatch.setattr(adapter.client, 'send_message', send)
    monkeypatch.setattr(adapter.client, 'upload_media', AsyncMock(return_value={'file_info': 'uploaded'}))
    events = AsyncMock()
    bus.subscribe(EVENT_MESSAGE_RECEIVED, events)
    await adapter._on_event('GROUP_AT_MESSAGE_CREATE', group_event('A'))
    message_a = events.await_args.args[0]
    with adapter.replying_to(message_a):
        await adapter.send(group_channel(), reply_to('A'))
        await adapter._on_event('GROUP_AT_MESSAGE_CREATE', group_event('B'))
        await adapter.send(group_channel(), [text_segment('continuation')])
        assert await adapter.send_file(group_channel(), 'notes.txt', base64.b64encode(b'notes').decode())
        await asyncio.create_task(adapter.send(group_channel(), [text_segment('outside the turn')]))

    first, second, file, outside = sent_bodies(send)
    assert [(body['msg_id'], body['msg_seq']) for body in (first, second, file, outside)] == [
        ('A', 1), ('A', 2), ('A', 3), ('B', 1),
    ]
    assert first['message_reference'] == {'message_id': 'idx-A'}
    assert all('message_reference' not in body for body in (second, file, outside))


async def test_recent_missing_timestamp_uses_socket_receive_time(qq_db, monkeypatch):
    adapter = QQBotAdapter(EventBus(), db=qq_db)
    adapter.gateway.connected = True
    send = AsyncMock(return_value={'id': 'receipt'})
    monkeypatch.setattr(adapter.client, 'send_message', send)
    monkeypatch.setattr(adapter, '_now', lambda: 1_000_000.0)
    monkeypatch.setattr(settings, 'qqbot_passive_window_s', 30)
    await adapter._on_event('GROUP_AT_MESSAGE_CREATE', {**group_event('queued'), '_received_at': 999_900.0})
    await adapter.send(group_channel(), reply_to('queued'))
    proactive, = sent_bodies(send)
    assert not {'msg_id', 'msg_seq', 'message_reference'} & proactive.keys()


@pytest.mark.parametrize('method', ['send', 'send_proactive'])
async def test_disconnect_during_mode_lookup_is_distinct_from_missing_receipt(qq_db, monkeypatch, method):
    adapter = QQBotAdapter(EventBus(), db=qq_db)
    adapter.gateway.connected = True
    send = AsyncMock(return_value={})
    monkeypatch.setattr(adapter.client, 'send_message', send)
    send_text = getattr(adapter, method)

    async def disconnect(_key):
        adapter.gateway.connected = False
        return None

    with monkeypatch.context() as patch:
        patch.setattr(qq_db, 'kv_get', disconnect)
        result = await send_text(group_channel(), [text_segment('message')])
    assert result.delivery_offline and not result.delivery_uncertain
    send.assert_not_awaited()

    adapter.gateway.connected = True
    result = await send_text(group_channel(), [text_segment('message')])
    assert not result.delivery_offline and result.delivery_uncertain and not result.segments
    send.assert_awaited_once()


@pytest.mark.parametrize('withdrawal', ['recall', 'delete'])
async def test_outbound_reference_keeps_its_chunk_and_respects_withdrawal(qq_db, monkeypatch, withdrawal):
    first = QQBotAdapter(EventBus(), db=qq_db)
    first.gateway.connected = True
    events = AsyncMock()
    first.bus.subscribe(EVENT_MESSAGE_RECEIVED, events)
    monkeypatch.setattr(settings, 'qqbot_text_chunk_limit', 200)
    first_chunk, second_chunk = '甲' * 200, '第二条'
    full_text = first_chunk + second_chunk
    monkeypatch.setattr(first.client, 'send_message', AsyncMock(side_effect=[
        {'id': 'receipt-1', 'ext_info': {'ref_idx': 'ref-1'}},
        {'id': 'receipt-2', 'ext_info': {'ref_idx': 'ref-2'}},
    ]))
    result = await first.send(group_channel(), [text_segment(full_text)])
    assert result.group_msg_id == 'receipt-1,receipt-2'
    await qq_db.execute(
        'INSERT INTO messages(id,channel_key,role,content,sender_id,sender_name,segments_json,platform_msg_id) '
        'VALUES(?,?,?,?,?,?,?,?)',
        ('assistant-turn', group_channel().key(), 'assistant', full_text, 'bot', 'Robot',
         json.dumps([seg.model_dump(mode='json') for seg in result.segments]), result.group_msg_id),
    )

    second = QQBotAdapter(EventBus(), db=qq_db)
    cold_events = AsyncMock()
    second.bus.subscribe(EVENT_MESSAGE_RECEIVED, cold_events)
    quote = group_event('quote')
    quote.update(message_type=103, msg_elements=[{'msg_idx': 'ref-2', 'content': 'platform copy'}],
                 message_scene={'ext': ['ref_msg_idx=ref-2']})
    for adapter, received in [(first, events), (second, cold_events)]:
        await adapter._on_event('GROUP_MESSAGE_CREATE', quote)
        assert received.await_args.args[0].segments[0].data == {
            'id': 'receipt-2', 'text': second_chunk, 'sender_id': 'bot', 'sender_name': 'Robot',
        }

    await second._on_event('GROUP_MESSAGE_CREATE', {**quote, 'group_openid': 'another-group', 'msg_elements': []})
    assert cold_events.await_args.args[0].segments[0].data == {'id': 'ref-2'}

    if withdrawal == 'recall':
        await qq_db.execute('UPDATE messages SET recalled_at=1 WHERE id=?', ('assistant-turn',))
    else:
        await qq_db.execute('DELETE FROM messages WHERE id=?', ('assistant-turn',))
    for adapter, received in [(first, events), (second, cold_events)]:
        await adapter._on_event('GROUP_MESSAGE_CREATE', {**quote, 'id': 'quote-after-withdrawal'})
        assert received.await_args.args[0].segments[0].data == {'id': 'receipt-2'}


@pytest.mark.parametrize('receipt', [{}, {'id': 'file-receipt'}])
async def test_send_file_requires_final_message_id(qq_db, monkeypatch, receipt):
    adapter = QQBotAdapter(EventBus(), db=qq_db)
    adapter.gateway.connected = True
    upload = AsyncMock(return_value={'file_info': 'uploaded'})
    send = AsyncMock(return_value=receipt)
    monkeypatch.setattr(adapter.client, 'upload_media', upload)
    monkeypatch.setattr(adapter.client, 'send_message', send)
    accepted = await adapter.send_file(group_channel(), 'report.txt', base64.b64encode(b'report').decode())
    assert accepted is bool(receipt)
    assert sent_bodies(send) == [{'msg_type': 7, 'media': {'file_info': 'uploaded'}}]


async def test_unmentioned_group_attachments_keep_voice_and_file_metadata(monkeypatch):
    adapter = QQBotAdapter(EventBus())
    events = AsyncMock()
    adapter.bus.subscribe(EVENT_MESSAGE_RECEIVED, events)
    download = AsyncMock()
    monkeypatch.setattr(adapter.client, 'download_attachment', download)
    await adapter._on_event('GROUP_MESSAGE_CREATE', {
        **group_event('attachments'), 'content': '', 'attachments': [
            {'content_type': 'voice', 'filename': 'voice.silk'},
            {'content_type': 'file', 'filename': 'report.pdf'},
        ],
    })
    message = events.await_args.args[0]
    assert not message.mentioned and message.raw_text == '[语音][文件]'
    assert [(part.type, part.data['name']) for part in message.segments] == [
        (SegmentType.VOICE, 'voice.silk'), (SegmentType.FILE, 'report.pdf'),
    ]
    assert all('attachment_context' not in part.data for part in message.segments)
    download.assert_not_awaited()


class GatewayFrames:
    close_code = 1000

    def __init__(self):
        self.frames = asyncio.Queue()
        self.sent = []

    def __aiter__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        pass

    async def recv(self):
        return await self.__anext__()

    async def __anext__(self):
        frame = await self.frames.get()
        if frame is None:
            raise StopAsyncIteration
        return json.dumps(frame)

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def close(self):
        self.frames.put_nowait(None)

    def event(self, kind, data, sequence):
        self.frames.put_nowait({'op': 0, 't': kind, 'd': data, 's': sequence})


async def test_gateway_retains_zero_sequence_for_heartbeat_and_resume(monkeypatch):
    first, second = GatewayFrames(), GatewayFrames()
    for socket in (first, second):
        socket.frames.put_nowait({'op': 10, 'd': {'heartbeat_interval': 45_000}})
    first.event('READY', {'session_id': 'session'}, 0)
    first.frames.put_nowait({'op': 1})
    await first.close()
    await second.close()
    sockets = iter((first, second))
    monkeypatch.setattr(qq_gateway.websockets, 'connect', lambda *_args, **_kw: next(sockets))
    gateway = QQBotGateway(token_fn=AsyncMock(return_value='token'), gateway_url_fn=AsyncMock(), on_event=AsyncMock())
    try:
        await gateway._connect_and_read()
        await gateway._connect_and_read()
        assert first.sent[-1] == {'op': 1, 'd': 0}
        assert second.sent == [{'op': 6, 'd': {'token': 'QQBot token', 'session_id': 'session', 'seq': 0}}]
    finally:
        await gateway.stop(drain_events=True)


async def test_hot_reload_drains_accepted_events_in_order_without_blocking_other_channels(qq_db, monkeypatch):
    monkeypatch.setattr(settings, 'qqbot_enabled', True)
    monkeypatch.setattr(settings, 'qqbot_app_id', 'test-app')
    monkeypatch.setattr(settings, 'qqbot_app_secret', 'test-secret')
    bus = EventBus()
    adapter = QQBotAdapter(bus, db=qq_db)
    slow_started, release_slow = asyncio.Event(), asyncio.Event()
    other_seen, socket_stopped, replacement_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    delivered = []
    first_gateway = adapter.gateway
    transmissions = []

    async def send(_client, *, scope, target_id, body):
        transmissions.append((scope, target_id, body))
        return {'id': 'sent'}
    frames = GatewayFrames()

    async def connect_first():
        try:
            return await first_gateway._read_loop(frames)
        finally:
            socket_stopped.set()

    async def connect_replacement(gateway):
        replacement_started.set()
        assert gateway.session_id == 'session'
        assert gateway.last_seq == 3
        next_frames = GatewayFrames()
        next_frames.event('RESUMED', {}, 4)
        next_frames.event('GROUP_AT_MESSAGE_CREATE', group_event('third'), 5)
        return await gateway._read_loop(next_frames)

    async def download(*_args):
        slow_started.set()
        await release_slow.wait()
        return None

    async def dispatch(message):
        delivered.append(message.msg_id)
        if message.msg_id == 'other':
            other_seen.set()
        if message.msg_id == 'third':
            third_seen.set()

    third_seen = asyncio.Event()
    monkeypatch.setattr(type(adapter.client), 'send_message', send)
    monkeypatch.setattr(first_gateway, '_connect_and_read', connect_first)
    monkeypatch.setattr(QQBotGateway, '_connect_and_read', connect_replacement)
    monkeypatch.setattr(adapter.client, 'download_attachment', download)
    bus.subscribe(EVENT_MESSAGE_RECEIVED, dispatch)
    frames.event('READY', {'session_id': 'session'}, 0)
    frames.event('GROUP_AT_MESSAGE_CREATE', {**group_event('first'), 'attachments': [
        {'content_type': 'file', 'url': 'https://multimedia.nt.qq.com.cn/download?fileid=slow'},
    ]}, 1)
    frames.event('GROUP_AT_MESSAGE_CREATE', group_event('second'), 2)
    frames.event('GROUP_AT_MESSAGE_CREATE', group_event('other', target='another-group'), 3)

    await adapter.start()
    reload_task = None
    try:
        await asyncio.wait_for(slow_started.wait(), timeout=1)
        await asyncio.wait_for(other_seen.wait(), timeout=1)
        assert delivered == ['other']
        await adapter.send(group_channel(), reply_to('first'))
        reload_task = asyncio.create_task(adapter.reload())
        await asyncio.wait_for(socket_stopped.wait(), timeout=1)
        assert not replacement_started.is_set()
        release_slow.set()
        await asyncio.wait_for(reload_task, timeout=1)
        await asyncio.wait_for(third_seen.wait(), timeout=1)
        assert delivered == ['other', 'first', 'second', 'third']
        await adapter.send(group_channel(), reply_to('first'))
        assert [(body['msg_id'], body['msg_seq'], body['message_reference']) for _, _, body in transmissions] == [
            ('first', 1, {'message_id': 'idx-first'}), ('first', 2, {'message_id': 'idx-first'}),
        ]
    finally:
        release_slow.set()
        if reload_task is not None:
            await asyncio.gather(reload_task, return_exceptions=True)
        await adapter.stop()


async def test_gateway_resumed_with_empty_string_payload_marks_connected(monkeypatch):
    frames = GatewayFrames()
    frames.frames.put_nowait({'op': 10, 'd': {'heartbeat_interval': 45_000}})
    frames.event('RESUMED', '', 12)
    await frames.close()
    monkeypatch.setattr(qq_gateway.websockets, 'connect', lambda *_args, **_kw: frames)
    seen_events: list[tuple[str, dict]] = []
    states: list[str] = []

    async def on_event(kind: str, data: dict) -> None:
        seen_events.append((kind, data))

    gateway = QQBotGateway(
        token_fn=AsyncMock(return_value='token'),
        gateway_url_fn=AsyncMock(),
        on_event=on_event,
        on_state=states.append,
    )
    gateway.session_id = 'sess-1'
    gateway.last_seq = 11
    try:
        await gateway._connect_and_read()
        assert gateway._attempt_established is True
        assert 'online' in states
        assert gateway.connected is True
        await gateway.stop(drain_events=True)
        assert seen_events == [('RESUMED', {})]
    finally:
        await gateway.stop(drain_events=True)
