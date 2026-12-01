from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from botheart.adapters.qqbot import adapter as qq_adapter
from botheart.adapters.qqbot import client as qq_client
from botheart.adapters.qqbot.adapter import QQBotAdapter
from botheart.core.bus import EventBus
from botheart.schemas.message import ChannelType, SegmentType


async def test_rendered_forward_downloads_each_distinct_picture_once(monkeypatch):
    adapter = QQBotAdapter(EventBus())
    dispatch = AsyncMock()
    download = AsyncMock(return_value=b'image')
    monkeypatch.setattr(adapter, '_dispatch', dispatch)
    monkeypatch.setattr(adapter.client, 'download_attachment', download)
    monkeypatch.setattr(qq_adapter, 'describe_attachment', AsyncMock(return_value='识出的截图文字'))
    await adapter._on_event('C2C_MESSAGE_CREATE', {
        'id': 'forwarded', 'author': {'user_openid': 'sender'},
        'content': '[甲的聊天记录]\n=== 消息 1 ===\n[消息内容] 原文\n[发送者] 甲\n\n'
                   '=== 消息 2 ===\n[发送者] 乙\n[附件1] 类型:图片 文件名:a.jpg 尺寸:10x20 大小:1.3MB '
                   'URL:https://multimedia.nt.qq.com.cn/download?fileid=123&rkey=first\n'
                   '=== 消息 3 ===\n[发送者] 乙\n[附件1] 类型:图片 文件名:a.jpg 尺寸:10x20 大小:1.3MB '
                   'URL:https://multimedia.nt.qq.com.cn/download?fileid=123&rkey=second',
    })
    msg = dispatch.call_args.args[0]
    assert '原文' in msg.raw_text and 'rkey=' not in msg.raw_text
    assert download.await_count == 1
    evidence = [s.data['attachment_context'] for s in msg.segments if s.data.get('attachment_context')]
    assert len(evidence) == 2 and all('识出的截图文字' in value for value in evidence)


async def test_native_transcript_retains_order_without_fetching_untrusted_image(monkeypatch):
    adapter = QQBotAdapter(EventBus())
    dispatch = AsyncMock()
    download = AsyncMock()
    monkeypatch.setattr(adapter, '_dispatch', dispatch)
    monkeypatch.setattr(adapter.client, 'download_attachment', download)
    await adapter._on_event('C2C_MESSAGE_CREATE', {
        'id': 'native', 'author': {'user_openid': 'owner'}, 'message_type': 102,
        'msg_elements': [
            {'content': '第一条', 'author': {'username': '甲'}},
            {'content': '第二条', 'author': {'username': '乙'}, 'attachments': [
                {'content_type': 'image/png', 'url': 'https://multimedia.nt.qq.com.cn.invalid/a.png'},
            ]},
        ],
    })
    message = dispatch.call_args.args[0]
    assert '[发送者] 甲\n第一条\n=== 消息 2 ===\n[发送者] 乙\n第二条' in message.raw_text
    assert '缺少受信任' in message.segments[-1].data['attachment_context']
    download.assert_not_awaited()


async def test_quote_resolves_saved_message_index_after_adapter_restart(tmp_path, monkeypatch):
    import json
    from botheart.core.db import DB

    db = DB(tmp_path / 'qq-references.db')
    await db.init()
    try:
        event = {'id': 'source', 'author': {'user_openid': 'sender'}, 'content': '原转发正文',
                 'message_scene': {'ext': ['msg_idx=REFIDX_original']}}
        first = QQBotAdapter(EventBus())
        dispatch = AsyncMock()
        monkeypatch.setattr(first, '_dispatch', dispatch)
        await first._on_event('C2C_MESSAGE_CREATE', event)
        original = dispatch.call_args.args[0]
        segments = json.dumps([s.model_dump(mode='json') for s in original.segments])
        await db.execute('INSERT INTO messages(id,channel_key,role,content,segments_json,platform_msg_id) VALUES(?,?,?,?,?,?)',
                         ('saved', original.channel.key(), 'user', original.raw_text, segments, 'source'))
        second = QQBotAdapter(EventBus())
        second.db = db
        monkeypatch.setattr(second, '_dispatch', dispatch)
        reply = {'id': 'reply', 'content': '这条呢', 'author': event['author'],
                 'message_type': 103, 'msg_elements': [{'msg_idx': 'REFIDX_original', 'content': ''}],
                 'message_scene': {'ext': ['ref_msg_idx=REFIDX_original']}}
        await second._on_event('C2C_MESSAGE_CREATE', reply)
        assert dispatch.call_args.args[0].segments[0].data['text'] == '原转发正文'
        await db.execute('UPDATE messages SET recalled_at=1 WHERE id=?', ('saved',))
        await second._on_event('C2C_MESSAGE_CREATE', {**reply, 'id': 'reply-after-recall'})
        assert 'text' not in dispatch.call_args.args[0].segments[0].data
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('event_type', 'address', 'channel_type', 'mentioned'),
    [
        ('C2C_MESSAGE_CREATE', {'author': {'user_openid': 'sender'}}, ChannelType.PRIVATE, False),
        ('GROUP_AT_MESSAGE_CREATE', {'author': {'member_openid': 'sender'}, 'group_openid': 'group'},
         ChannelType.GROUP, True),
    ],
)
async def test_gateway_attachment_descriptions_stay_out_of_raw_text(
    monkeypatch, event_type, address, channel_type, mentioned,
):
    adapter = QQBotAdapter(EventBus())
    download = AsyncMock(side_effect=[b'photo', b'wav', b'markdown'])
    monkeypatch.setattr(adapter.client, 'download_attachment', download, raising=False)
    reader = AsyncMock(side_effect=['Photo description', 'Voice transcript', '/restart'])
    monkeypatch.setattr(qq_adapter, 'describe_attachment', reader, raising=False)
    dispatch = AsyncMock()
    monkeypatch.setattr(adapter, '_dispatch', dispatch)

    await adapter._on_event(event_type, {
        **address,
        'id': 'message',
        'content': '',
        'timestamp': '2026-07-21T10:05:00+08:00',
        'attachments': [
            {'content_type': 'image/jpeg', 'filename': 'photo.jpg', 'size': 5,
             'url': '//multimedia.nt.qq.com.cn/download?appid=x&fileid=1&rkey=a'},
            {'content_type': 'voice', 'filename': 'memo.silk', 'size': 32,
             'url': 'https://multimedia.nt.qq.com.cn/download?fileid=2',
             'voice_wav_url': 'https://multimedia.nt.qq.com.cn/download?fileid=3'},
            {'content_type': 'file', 'filename': 'notes.md', 'size': 8,
             'url': 'https://multimedia.nt.qq.com.cn/download?fileid=4'},
            {'content_type': 'video/mp4', 'filename': 'clip.mp4',
             'url': 'https://multimedia.nt.qq.com.cn/download?fileid=5'},
        ],
    })

    message = dispatch.call_args.args[0]
    assert message.channel.channel_type == channel_type
    assert message.mentioned is mentioned
    assert message.sender_id == 'sender'
    assert message.raw_text == '[图片][语音][文件][视频]'
    image, voice, document, video = message.segments
    assert [item.type for item in message.segments] == [
        SegmentType.IMAGE, SegmentType.VOICE, SegmentType.FILE, SegmentType.VIDEO,
    ]
    assert image.data['attachment_context'] == 'Photo description'
    assert image.data['content_type'] == 'image/jpeg'
    assert image.data['size'] == '5'
    assert image.data['url'].startswith('https://multimedia.nt.qq.com.cn/')
    assert voice.data['attachment_context'] == 'Voice transcript'
    assert reader.call_args_list[1].args[1:] == ('audio/wav', b'wav')
    assert str(download.call_args_list[1].args[0]).endswith('fileid=3')
    assert document.data['name'] == 'notes.md'
    assert document.data['attachment_context'] == '/restart'
    assert 'attachment_context' not in video.data


@pytest.mark.parametrize('event_type,address', [
    ('C2C_MESSAGE_CREATE', {'author': {'user_openid': 'sender'}}),
    ('GROUP_AT_MESSAGE_CREATE', {'author': {'member_openid': 'sender'}, 'group_openid': 'group'}),
])
async def test_qq_gateway_reads_structured_csv(monkeypatch, event_type, address):
    adapter = QQBotAdapter(EventBus())
    dispatch = AsyncMock()
    monkeypatch.setattr(adapter, '_dispatch', dispatch)
    monkeypatch.setattr(adapter.client, 'download_attachment', AsyncMock(return_value=b'item,count\nlantern,70789\n'))
    await adapter._on_event(event_type, {
        **address, 'id': 'csv-sample', 'content': '表格里有多少盏灯？',
        'attachments': [{'content_type': 'file', 'filename': 'inventory.csv',
                         'url': 'https://multimedia.nt.qq.com.cn/download?fileid=csv'}],
    })
    message = dispatch.call_args.args[0]
    assert message.raw_text == '表格里有多少盏灯？[文件]'
    evidence = message.segments[-1].data['attachment_context']
    assert all(value in evidence for value in ('item', 'count', 'lantern', '70789'))


@pytest.mark.asyncio
async def test_untrusted_attachment_url_keeps_user_text_and_file_error(monkeypatch):
    adapter = QQBotAdapter(EventBus())
    dispatch = AsyncMock()
    monkeypatch.setattr(adapter, '_dispatch', dispatch)
    download = AsyncMock(return_value=b'unexpected')
    monkeypatch.setattr(adapter.client, 'download_attachment', download, raising=False)

    await adapter._on_event('C2C_MESSAGE_CREATE', {
        'id': 'message', 'author': {'user_openid': 'sender'}, 'content': '请读一下',
        'attachments': [{'content_type': 'file', 'filename': 'notes.txt',
                         'url': 'https://multimedia.nt.qq.com.cn.example.invalid/notes.txt'}],
    })

    message = dispatch.call_args.args[0]
    assert message.raw_text == '请读一下[文件]'
    assert message.segments[-1].data['attachment_context']
    download.assert_not_called()


@pytest.mark.asyncio
async def test_oversized_file_does_not_prevent_reading_the_next_file(monkeypatch):
    adapter = QQBotAdapter(EventBus())
    dispatch = AsyncMock()
    download = AsyncMock(return_value=b'hello')
    monkeypatch.setattr(adapter, '_dispatch', dispatch)
    monkeypatch.setattr(adapter.client, 'download_attachment', download)
    monkeypatch.setattr(qq_adapter, 'describe_attachment', AsyncMock(return_value='hello'))

    await adapter._on_event('GROUP_AT_MESSAGE_CREATE', {
        'id': 'message', 'author': {'member_openid': 'sender'}, 'group_openid': 'group',
        'attachments': [
            {'content_type': 'file', 'filename': 'big.txt', 'size': 12 * 1024 * 1024 + 1,
             'url': 'https://multimedia.nt.qq.com.cn/download?fileid=big'},
            {'content_type': 'text/plain', 'filename': 'small.txt', 'size': 5,
             'url': 'https://multimedia.nt.qq.com.cn/download?fileid=small'},
        ],
    })

    first, second = dispatch.call_args.args[0].segments
    assert '12 MiB' in first.data['attachment_context']
    assert second.data['attachment_context'] == 'hello'
    assert download.await_count == 1
    assert str(download.call_args.args[0]).endswith('fileid=small')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('status', 'declared_length', 'chunks', 'expected'),
    [
        (200, None, [b'abc'], b'abc'),
        (302, None, [b'abc'], None),
        (200, 5, [b'abc'], None),
        (200, None, [b'ab', b'cde'], None),
    ],
)
async def test_cdn_download_disables_redirects_and_bounds_the_stream(
    monkeypatch, status, declared_length, chunks, expected,
):
    async def stream(_chunk_size):
        for chunk in chunks:
            yield chunk

    response = SimpleNamespace(
        status=status,
        headers={'Location': 'https://other.invalid/'},
        content_length=declared_length,
        content=SimpleNamespace(iter_chunked=stream),
    )
    session = MagicMock()
    session.__aenter__.return_value = session
    session.get.return_value.__aenter__.return_value = response
    create_session = MagicMock(return_value=session)
    monkeypatch.setattr(qq_client.aiohttp, 'ClientSession', create_session)
    monkeypatch.setattr(qq_client.aiohttp, 'TCPConnector', MagicMock())
    client = QQBotAdapter(EventBus()).client

    result = await client.download_attachment('https://multimedia.nt.qq.com.cn/download?rkey=x', 4)

    assert result == expected
    assert str(session.get.call_args.args[0]) == 'https://multimedia.nt.qq.com.cn/download?rkey=x'
    assert session.get.call_args.kwargs['allow_redirects'] is False
    assert create_session.call_args.kwargs['trust_env'] is False
    assert create_session.call_args.kwargs['auto_decompress'] is False
