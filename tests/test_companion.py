import asyncio
import hashlib
import sqlite3
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from botheart.core.db import DB
from botheart.identity.companion import CompanionDevices
from botheart.memory.scope import resolve_sources
from botheart.schemas.message import ChatChannel, ChannelType, Platform
from botheart.web.companion import companion_router


@pytest.mark.asyncio
async def test_pairing_uses_same_person_without_management_authority(tmp_path):
    db = DB(tmp_path / 'companion.db')
    await db.init()
    try:
        await db.execute("INSERT INTO persons(id,name) VALUES('person','本人'),('other','另一人')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','owner','person',1),('qqbot','other','other',0)")
        await db.execute("INSERT INTO messages(id,channel_key,role,content) VALUES('source','qqbot:private:owner','user','线上课')")
        devices = CompanionDevices(db)
        with pytest.raises(ValueError):
            await devices.issue('qqbot', 'other')
        code = await devices.issue('qqbot', 'owner')
        outcomes = await asyncio.gather(devices.redeem(code), devices.redeem(code), return_exceptions=True)
        token, = [item for item in outcomes if isinstance(item, str)]
        assert isinstance(next(item for item in outcomes if not isinstance(item, str)), ValueError)
        device = await devices.authenticate(token)
        assert device['person_id'] == 'person'
        channel = ChatChannel(platform=Platform.COMPANION, channel_type=ChannelType.PRIVATE, channel_id=device['channel_id'])
        source, = await resolve_sources(db, device['person_id'], channel.key(), ['message:source'])
        assert source['content'] == '线上课'
        async def reply(actual_channel, person, text, *, paired_qq):
            assert paired_qq.key() == 'qqbot:private:owner'
            assert person == 'person' and actual_channel.key() == channel.key() and text == '回看线上课'
            return '读到了线上课'
        app = FastAPI()
        app.include_router(companion_router(db, SimpleNamespace(handle_companion=reply)))
        headers = {'Authorization': 'Bearer '+token}
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://example.invalid') as client:
            assert (await client.get('/companion/v1/messages')).status_code == 401
            history = (await client.get('/companion/v1/messages', headers=headers)).json()
            assert history['messages'] == [] and history['supports_attachments'] is True
            assert len(history['chat_identity']) == 64
            assert (await client.post('/companion/v1/chat', headers=headers, json={'text':'回看线上课'})).json() == {'reply':'读到了线上课'}
            assert (await client.get('/api/settings', headers=headers)).status_code == 404
            assert (await client.delete('/companion/v1/device', headers=headers)).status_code == 204
            assert (await client.get('/companion/v1/messages', headers=headers)).status_code == 401
    finally:
        await db.close()


@asynccontextmanager
async def companion_client(db, handler, scheduler=None):
    app = FastAPI()
    app.include_router(companion_router(db, SimpleNamespace(handle_companion=handler), scheduler))
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://example.invalid') as client:
        yield client


async def owner_headers(db, owner):
    await db.execute('INSERT INTO persons(id,name) VALUES(?,?)', (owner, owner))
    await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot',?,?,1)",
                     (owner, owner))
    devices = CompanionDevices(db)
    token = await devices.redeem(await devices.issue('qqbot', owner))
    return {'Authorization': 'Bearer ' + token}


async def test_device_revocation_is_individual_and_idle_tokens_expire(tmp_path):
    import time

    db = DB(tmp_path / 'devices.db')
    await db.init()
    try:
        devices = CompanionDevices(db)
        first = (await owner_headers(db, 'owner'))['Authorization'].split()[1]
        second = await devices.redeem(await devices.issue('qqbot', 'owner'))
        items = await devices.list_devices()
        assert len(items) == 2 and all('token_hash' not in item for item in items)
        assert await devices.revoke_device(items[0]['id'])
        assert sum([await devices.authenticate(first) is not None, await devices.authenticate(second) is not None]) == 1
        await db.execute('UPDATE companion_devices SET last_seen_at=?', (time.time() - 91 * 86400,))
        assert await devices.authenticate(first) is None and await devices.authenticate(second) is None
    finally:
        await db.close()


async def test_legacy_companion_pairing_survives_device_metadata_migration(tmp_path):
    path = tmp_path / 'legacy.db'
    token = 'bhd_' + 'a' * 43
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE companion_devices(token_hash TEXT PRIMARY KEY, channel_id TEXT NOT NULL, '
                     'person_id TEXT NOT NULL, platform TEXT NOT NULL, account TEXT NOT NULL)')
        conn.execute('INSERT INTO companion_devices VALUES(?,?,?,?,?)',
                     (hashlib.sha256(token.encode()).hexdigest(), 'legacy-channel', 'owner', 'qqbot', 'owner'))
    db = DB(path)
    await db.init()
    try:
        await db.execute("INSERT INTO persons(id,name) VALUES('owner','owner')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','owner','owner',1)")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id) VALUES('companion','legacy-channel','owner')")
        devices = CompanionDevices(db)
        authed = await devices.authenticate(token)
        assert authed is not None and len(authed['id']) == 32
        assert {k: v for k, v in authed.items() if k != 'id'} == {
            'person_id': 'owner', 'channel_id': 'legacy-channel', 'platform': 'qqbot', 'account': 'owner',
        }
        device, = await devices.list_devices()
        assert device['id'] == authed['id'] and device['last_seen_at'] >= device['created_at'] > 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_pair_persists_optional_device_label(tmp_path):
    db = DB(tmp_path / 'labels.db')
    await db.init()
    try:
        await owner_headers(db, 'owner')
        devices = CompanionDevices(db)
        async with companion_client(db, None) as client:
            code = await devices.issue('qqbot', 'owner')
            oversized = await client.post('/companion/v1/pair', json={'code': code, 'label': 'a' * 81})
            assert oversized.status_code == 422
            response = await client.post('/companion/v1/pair', json={'code': code, 'label': '  我的手机  '})
            assert response.status_code == 200
            active = (await client.get('/companion/v1/messages', headers={
                'Authorization': 'Bearer ' + response.json()['token'],
            })).json()
            assert active['chat_identity'] == response.json()['chat_identity']
            assert set(response.json()) == {'token', 'chat_identity'}
            assert await devices.authenticate(response.json()['token']) is not None
        assert {item['label'] for item in await devices.list_devices()} == {'', '我的手机'}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_legacy_companion_receipt_timestamps_are_backfilled(tmp_path):
    path = tmp_path / 'legacy-receipts.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE companion_receipts(channel_key TEXT NOT NULL, request_id TEXT NOT NULL, '
                     'text_hash TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY(channel_key,request_id))')
        conn.execute("INSERT INTO companion_receipts VALUES('channel','request','hash','completed')")
    before = int(time.time())
    db = DB(path)
    await db.init()
    try:
        row = await db.query_one('SELECT * FROM companion_receipts')
        assert row['status'] == 'completed' and row['text_hash'] == 'hash'
        assert before <= row['created_at'] <= time.time()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_chat_prunes_old_terminal_receipts_without_replaying_active_claims(tmp_path):
    db = DB(tmp_path / 'retention.db')
    await db.init()
    calls = []

    async def reply(channel, person, text, *, receipt=None, paired_qq=None):
        calls.append(text)
        return '收到'

    try:
        headers = await owner_headers(db, 'owner')
        aged_ids = {status: str(uuid4()) for status in ('pending', 'accepted', 'completed', 'rejected')}
        device = await CompanionDevices(db).authenticate(headers['Authorization'].split()[1])
        channel_key = 'companion:private:' + device['channel_id']
        text_hash = hashlib.sha256(b'old').hexdigest()
        old = time.time() - 31 * 86400
        recent_id = str(uuid4())
        for status, request_id in aged_ids.items():
            await db.execute('INSERT INTO companion_receipts(channel_key,request_id,text_hash,status,created_at) '
                             'VALUES(?,?,?,?,?)', (channel_key, request_id, text_hash, status, old))
        await db.execute('INSERT INTO companion_receipts(channel_key,request_id,text_hash,status,created_at) '
                         'VALUES(?,?,?,?,?)', (channel_key, recent_id, text_hash, 'completed', time.time()))

        new_id = str(uuid4())
        before = time.time()
        async with companion_client(db, reply) as client:
            response = await client.post('/companion/v1/chat', headers=headers, json={'text': 'new', 'request_id': new_id})
            assert response.json()['receipt']['status'] == 'completed'
            for status in ('pending', 'accepted'):
                request_id = aged_ids[status]
                response = await client.post('/companion/v1/chat', headers=headers,
                                             json={'text': 'old', 'request_id': request_id})
                assert response.json() == {'receipt': {'request_id': request_id, 'status': status}}
            expired = await client.get('/companion/v1/messages', headers={
                **headers, 'X-BotHeart-Request-Id': aged_ids['completed'],
            })
            assert expired.json()['receipt']['status'] == 'unknown'
        assert calls == ['new']
        rows = {row['request_id']: row['created_at'] for row in await db.query('SELECT request_id,created_at FROM companion_receipts')}
        assert set(rows) == {aged_ids['pending'], aged_ids['accepted'], recent_id, new_id}
        assert before <= rows[new_id] <= time.time()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_companion_claim_is_atomic_and_receipt_is_scoped_and_durable(tmp_path):
    path = tmp_path / 'receipts.db'
    db, peer = DB(path), DB(path)
    await db.init()
    await peer.init()
    request_id = '55bb7f51-e577-430d-b79d-b363f64519c6'
    body = {'text': '回看线上课', 'request_id': request_id}
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def reply(channel, person, text, *, receipt=None, paired_qq=None):
        calls.append((person, text))
        entered.set()
        await finish.wait()
        return '查到了'

    try:
        headers = await owner_headers(db, 'owner')
        other = await owner_headers(db, 'other')
        devices = CompanionDevices(db)
        another_token = await devices.redeem(await devices.issue('qqbot', 'owner'))
        check = {'Authorization': 'Bearer ' + another_token, 'X-BotHeart-Request-Id': request_id}
        async with companion_client(db, reply) as client, companion_client(peer, reply) as second:
            request = asyncio.create_task(client.post('/companion/v1/chat', headers=headers, json=body))
            processing = asyncio.create_task(entered.wait())
            try:
                done, _ = await asyncio.wait([request, processing], timeout=5, return_when=asyncio.FIRST_COMPLETED)
                assert entered.is_set(), request.result().text if request in done else 'Claim did not reach handler'
                duplicate = await asyncio.wait_for(second.post('/companion/v1/chat', headers=check, json=body), timeout=5)
                assert duplicate.json() == {'receipt': {'request_id': request_id, 'status': 'pending'}}
                conflict = await asyncio.wait_for(second.post('/companion/v1/chat', headers=check,
                                                              json={**body, 'text': '不同正文'}), timeout=5)
                assert conflict.status_code == 409
                own = await second.get('/companion/v1/messages', headers=check)
                assert own.json()['receipt'] == {'request_id': request_id, 'status': 'pending'}
                foreign = await second.get('/companion/v1/messages', headers={**check, **other})
                assert foreign.json()['receipt'] == {'request_id': request_id, 'status': 'unknown'}
                original = (await second.get('/companion/v1/messages', headers=headers)).json()
                assert own.json()['chat_identity'] == original['chat_identity']
                assert foreign.json()['chat_identity'] != original['chat_identity']
                assert foreign.json()['messages'] == []
                assert (await second.get('/companion/v1/messages', headers={'X-BotHeart-Request-Id': request_id})).status_code == 401
            finally:
                finish.set()
                processing.cancel()
                await asyncio.gather(processing, return_exceptions=True)
                response = await request
            assert response.json() == {'reply': '查到了', 'receipt': {'request_id': request_id, 'status': 'completed'}}
    finally:
        await peer.close()
        await db.close()

    restarted = DB(path)
    await restarted.init()
    try:
        async with companion_client(restarted, reply) as client:
            receipt = {'request_id': request_id, 'status': 'completed'}
            assert (await client.get('/companion/v1/messages', headers=check)).json()['receipt'] == receipt
            assert (await client.post('/companion/v1/chat', headers=headers, json=body)).json() == {'receipt': receipt}
            assert (await client.post('/companion/v1/chat', headers=other, json=body)).json()['reply'] == '查到了'
            assert (await client.delete('/companion/v1/device', headers=check)).status_code == 204
            assert (await client.get('/companion/v1/messages', headers=check)).status_code == 401
        assert calls == [('owner', '回看线上课'), ('other', '回看线上课')]
    finally:
        await restarted.close()


async def test_chat_attachments_are_private_and_bound_to_receipts(tmp_path):
    from base64 import b64encode
    from uuid import uuid4

    db = DB(tmp_path / 'attachments.db')
    await db.init()
    calls = []

    async def reply(channel, person, text, *, receipt, attachments, paired_qq):
        calls.append((text, attachments[0].data['attachment_context']))
        return '读到了'

    try:
        owner = await owner_headers(db, 'owner')
        other = await owner_headers(db, 'other')
        async with companion_client(db, reply) as client:
            root = '/companion/v1'
            payload = {'name': 'notes.txt', 'mime': 'text/plain', 'data': b64encode(b'unique attachment text').decode()}
            uploaded = await client.post(root + '/attachments', headers=owner, json=payload)
            assert uploaded.status_code == 200, uploaded.text
            item = uploaded.json()
            url = root + '/attachments/' + item['id']
            assert (await client.get(url, headers=other)).status_code == 404
            assert (await client.get(url, headers=owner)).json() == {**item, 'data': payload['data']}
            body = {'text': '', 'request_id': str(uuid4()), 'attachments': [item['id']]}
            assert (await client.post(root + '/chat', headers=other, json=body)).status_code == 404
            result = await client.post(root + '/chat', headers=owner, json=body)
            assert result.status_code == 200, result.text
            retry = await client.post(root + '/chat', headers=owner, json=body)
            assert retry.json()['receipt'] == result.json()['receipt']
            conflict = await client.post(root + '/chat', headers=owner, json={**body, 'text': '改了附言'})
            assert conflict.status_code == 409
            assert len(calls) == 1 and 'unique attachment text' in calls[0][1]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_companion_never_replays_a_claim_after_interruption(tmp_path):
    path = tmp_path / 'interrupted.db'
    request_id = '6d43f676-3992-4f54-ac15-c6d10b3c52ea'
    body = {'text': '可能正在处理', 'request_id': request_id}
    calls = 0

    async def interrupted(channel, person, text, *, receipt=None, paired_qq=None):
        nonlocal calls
        calls += 1
        raise asyncio.CancelledError

    db = DB(path)
    await db.init()
    try:
        headers = await owner_headers(db, 'owner')
        async with companion_client(db, interrupted) as client:
            with pytest.raises(asyncio.CancelledError):
                await client.post('/companion/v1/chat', headers=headers, json=body)
    finally:
        await db.close()

    db = DB(path)
    await db.init()
    try:
        async with companion_client(db, interrupted) as client:
            request_headers = {**headers, 'X-BotHeart-Request-Id': request_id}
            receipt = {'request_id': request_id, 'status': 'pending'}
            assert (await client.get('/companion/v1/messages', headers=request_headers)).json()['receipt'] == receipt
            assert (await client.post('/companion/v1/chat', headers=headers, json=body)).json() == {'receipt': receipt}
            assert calls == 1
    finally:
        await db.close()


async def test_companion_rejects_failed_claim_before_message_commit(tmp_path, monkeypatch):
    from base64 import b64encode
    from botheart.core import chat_attachments

    db = DB(tmp_path / 'failed-claim.db')
    await db.init()
    calls = []

    async def fails(*args):
        raise RuntimeError('extractor unavailable')

    async def reply(*args, **kwargs):
        calls.append(kwargs)
        return '收到'

    try:
        owner = await owner_headers(db, 'owner')
        root = '/companion/v1'
        async with companion_client(db, reply) as client:
            upload = await client.post(root + '/attachments', headers=owner, json={
                'name': 'notes.txt', 'mime': 'text/plain', 'data': b64encode(b'draft').decode(),
            })
            attachment = upload.json()['id']
            body = {'request_id': str(uuid4()), 'attachments': [attachment]}
            with monkeypatch.context() as patch:
                patch.setattr(chat_attachments, 'describe_attachment', fails)
                rejected = await client.post(root + '/chat', headers=owner, json=body)
                assert rejected.json()['receipt']['status'] == 'rejected'
            history = await client.get(root + '/messages', headers={**owner, 'X-BotHeart-Request-Id': body['request_id']})
            assert history.json()['receipt'] == rejected.json()['receipt']
            assert history.json()['messages'] == []
            assert (await client.post(root + '/chat', headers=owner, json=body)).json() == rejected.json()
            assert calls == []
            retried = await client.post(root + '/chat', headers=owner, json={**body, 'request_id': str(uuid4())})
            assert retried.json()['receipt']['status'] == 'completed'
            assert len(calls) == 1
    finally:
        await db.close()


async def test_companion_history_paginates_and_scopes_attachment_storage(tmp_path, monkeypatch):
    from base64 import b64encode
    from botheart.core import chat_attachments
    from botheart.web import companion

    db = DB(tmp_path / 'storage.db')
    await db.init()
    monkeypatch.setattr(companion, 'MAX_ATTACHMENT_STORAGE_BYTES', 8)
    monkeypatch.setattr(chat_attachments.asr.settings, 'asr_enabled', False)
    monkeypatch.setattr(chat_attachments.asr.settings, 'video_asr_model', '')
    try:
        owner, other = await owner_headers(db, 'owner'), await owner_headers(db, 'other')
        owner_token = owner['Authorization'].split()[1]
        key = 'companion:private:' + (await CompanionDevices(db).authenticate(owner_token))['channel_id']
        await db.execute_many('INSERT INTO messages(id,channel_key,role,content,ts) VALUES(?,?,?,?,?)',
                              [(str(i), key, 'user', str(i), 100) for i in range(53)])
        root = '/companion/v1'
        async with companion_client(db, None) as client:
            payload = {'name': 'test.txt', 'mime': 'text/plain', 'data': b64encode(b'12345678').decode()}
            upload = await client.post(root + '/attachments', headers=owner, json=payload)
            item = upload.json()
            await db.execute('UPDATE companion_attachments SET message_id=? WHERE id=?', ('1', item['id']))
            await db.execute('UPDATE messages SET segments_json=? WHERE id=?',
                             ('[{"type":"file","data":{"companion_attachment_id":"' + item['id'] +
                              '","name":"test.txt","mime":"text/plain"}}]', '1'))
            first = (await client.get(root + '/messages', headers=owner)).json()
            assert first['supports_voice_transcription'] is False
            monkeypatch.setattr(chat_attachments.asr.settings, 'asr_enabled', True)
            monkeypatch.setattr(chat_attachments.asr.settings, 'asr_model', 'whisper-1')
            assert (await client.get(root + '/messages', headers=owner)).json()['supports_voice_transcription'] is True
            assert [row['content'] for row in first['messages']] == [str(i) for i in range(3, 53)]
            await db.execute('INSERT INTO messages(id,channel_key,role,content,ts) VALUES(?,?,?,?,?)',
                             ('new', key, 'assistant', 'new', 100))
            older = (await client.get(root + '/messages', headers=owner, params={'before': first['next_before']})).json()
            assert [row['content'] for row in older['messages']] == ['0', '1', '2']
            assert older['next_before'] is None and older['messages'][1]['attachments'] == [item]
            storage = root + '/attachments/storage'
            download = root + '/attachments/' + item['id']
            assert (await client.get(storage, headers=owner)).json()['used_bytes'] == 8
            assert (await client.get(storage, headers=other)).json()['used_bytes'] == 0
            assert (await client.delete(download, headers=other)).status_code == 404
            full = await client.post(root + '/attachments', headers=owner, json=payload)
            assert full.status_code == 413 and full.headers['X-BotHeart-Error'] == 'attachment_storage_full'
            assert (await client.delete(download, headers=owner)).status_code == 204
            assert (await client.get(download, headers=owner)).status_code == 404
            updated = (await client.get(root + '/messages', headers=owner, params={'before': first['next_before']})).json()
            assert updated['messages'][1]['attachment_removed'] is True
            assert 'attachments' not in updated['messages'][1]
            assert (await client.get(storage, headers=owner)).json()['used_bytes'] == 0
            again = (await client.post(root + '/attachments', headers=owner, json=payload)).json()
            await db.execute('UPDATE companion_attachments SET message_id=? WHERE id=?', ('1', again['id']))
            await db.execute('DELETE FROM messages WHERE id=?', ('1',))
            assert await db.query_one('SELECT 1 FROM companion_attachments WHERE id=?', (again['id'],)) is None
            monkeypatch.setattr(companion, 'MAX_ATTACHMENT_STORAGE_BYTES', 24)
            sent = (await client.post(root + '/attachments', headers=owner, json=payload)).json()
            await db.execute('UPDATE companion_attachments SET message_id=? WHERE id=?', ('2', sent['id']))
            active = (await client.post(root + '/attachments', headers=owner, json=payload)).json()
            await db.execute('UPDATE companion_attachments SET request_id=? WHERE id=?', (str(uuid4()), active['id']))
            abandoned = (await client.post(root + '/attachments', headers=owner, json=payload)).json()
            await db.execute('UPDATE companion_attachments SET created_at=0 WHERE id=?', (abandoned['id'],))
            assert (await client.delete(root + '/attachments/' + active['id'], headers=owner)).status_code == 404
            assert (await client.delete(storage, headers=owner)).json() == {
                'used_bytes': 8, 'sent_bytes': 0, 'limit_bytes': 24,
            }
            assert (await client.get(root + '/attachments/' + active['id'], headers=owner)).status_code == 200
            assert await db.query_one('SELECT content FROM messages WHERE id=?', ('2',)) == {'content': '2'}
    finally:
        await db.close()


async def test_legacy_attachment_cleanup_preserves_restorable_messages(tmp_path, monkeypatch):
    from botheart.core import db as db_module

    path = tmp_path / 'legacy-attachment-storage.db'
    db = DB(path)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(db_module, '_MIGRATIONS', db_module._MIGRATIONS[:4])
            await db.init()
        key = 'companion:private:old'
        await db.execute('INSERT INTO messages(id,channel_key,role) VALUES(?,?,?)', ('visible', key, 'user'))
        await db.execute('INSERT INTO message_trash(id,channel_key,role,deleted_at,snapshot) VALUES(?,?,?,?,?)',
                         ('restorable', key, 'user', 10, '{}'))
        await db.execute_many('INSERT INTO companion_attachments(id,channel_key,name,mime,body,byte_count,created_at,message_id) '
                              'VALUES(?,?,?,?,?,?,?,?)', [
                                  (message, key, 'name', 'text/plain', b'x', 1, time.time(), message)
                                  for message in ('visible', 'restorable', 'orphan')
                              ])
        await db.init()
        remaining = await db.query('SELECT id FROM companion_attachments ORDER BY id')
        assert remaining == [{'id': 'restorable'}, {'id': 'visible'}]
        await db.execute('UPDATE message_trash SET snapshot=NULL WHERE id=?', ('restorable',))
        await db.execute('UPDATE messages SET recalled_at=10 WHERE id=?', ('visible',))
        assert await db.query('SELECT id FROM companion_attachments') == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_study_api_scopes_reads_and_acknowledgements(tmp_path, monkeypatch):
    from botheart.config import settings
    from botheart.ysu.study import StudyTasks

    monkeypatch.setattr(settings, 'ysu_owner_channel', 'qqbot:private:owner')
    db = DB(tmp_path / 'study.db')
    await db.init()
    try:
        owner = await owner_headers(db, 'owner')
        other = await owner_headers(db, 'other')
        tasks = StudyTasks(db)
        task = await tasks.create('owner', 'qqbot:private:owner', 'qq', 'event-1', '高等数学', 4102444800000)
        duplicate = await tasks.create('owner', 'qqbot:private:owner', 'qq', 'event-1', '其他考试', 4102444801000)
        assert duplicate == task
        async with companion_client(db, None) as client:
            path = '/companion/v1/study'
            start = {'id': task['id'], 'status': 'started'}
            assert (await client.get(path)).status_code == 401
            assert (await client.post(path, json=start)).status_code == 401
            assert (await client.get(path, headers=other)).json() == {'study': None}
            assert (await client.post(path, headers=other, json=start)).status_code == 404
            assert (await client.get(path, headers=owner)).json() == {'study': task}
            stop = {'id': task['id'], 'status': 'stopped'}
            assert (await client.post(path, headers=other, json=stop)).status_code == 404
            for body in (start, start, stop, stop):
                result = await client.post(path, headers=owner, json=body)
                assert result.json() == {'study': {**task, 'status': body['status']}}
                assert (await client.get(path, headers=owner)).json() == result.json()
            assert (await client.delete('/companion/v1/device', headers=owner)).status_code == 204
            assert (await client.get(path, headers=owner)).status_code == 401
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_study_chat_preserves_old_client_and_dedupes_receipt(tmp_path, monkeypatch):
    from botheart.config import settings
    from botheart.schemas.message import ChatMessage
    from botheart.ysu import study

    monkeypatch.setattr(settings, 'ysu_owner_channel', 'qqbot:private:owner')

    async def lookup():
        return [study.ExamSlot('高等数学', '2099-12-19', '09:00', None)]

    monkeypatch.setattr(study, 'query_exam_slots', lookup)
    db = DB(tmp_path / 'study-chat.db')
    await db.init()
    try:
        headers = await owner_headers(db, 'owner')

        async def handler(channel, person_id, text, *, receipt=None, paired_qq=None, device_id=''):
            msg = ChatMessage(platform=channel.platform, channel=channel, sender_id=channel.channel_id,
                              sender_name='本人', raw_text=text, msg_id=receipt.request_id if receipt else '',
                              paired_qq=paired_qq, companion_device_id=device_id)
            return await study.study_reply(db, msg, person_id) or '普通回复'

        async with companion_client(db, handler) as client:
            path = '/companion/v1/chat'
            plain = await client.post(path, headers=headers, json={'text': '我明天要复习'})
            assert plain.json() == {'reply': '普通回复'}
            body = {'text': '我要复习高等数学', 'request_id': '40000000-0000-4000-8000-000000000001'}
            first = await client.post(path, headers=headers, json=body)
            assert first.json()['study']['subject'] == '高等数学'
            assert first.json()['study']['source'] == 'app'
            assert '尚未开始' in first.json()['reply']
            replay = await client.post(path, headers=headers, json=body)
            assert replay.json() == {'receipt': first.json()['receipt']}
            assert (await client.get('/companion/v1/study', headers=headers)).json()['study'] == first.json()['study']
            assert (await db.query_one('SELECT COUNT(*) AS n FROM study_tasks'))['n'] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_study_with_unknown_exam_start_cannot_set_monitoring_end(tmp_path, monkeypatch):
    from botheart.config import settings
    from botheart.schemas.message import ChatMessage
    from botheart.ysu import study

    monkeypatch.setattr(settings, 'ysu_owner_channel', 'qqbot:private:owner')

    async def lookup():
        return [study.ExamSlot('高等数学', '2099-12-19', None, '11:00')]

    monkeypatch.setattr(study, 'query_exam_slots', lookup)
    db = DB(tmp_path / 'study-unknown.db')
    await db.init()
    try:
        headers = await owner_headers(db, 'owner')
        channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
        msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner', sender_name='本人',
                          raw_text='我要复习高等数学')
        assert '开考时间' in await study.study_reply(db, msg, 'owner')
        async with companion_client(db, None) as client:
            assert (await client.get('/companion/v1/study', headers=headers)).json() == {'study': None}
    finally:
        await db.close()


@pytest.fixture
def exam_snapshot(monkeypatch):
    import json

    from botheart.config import settings
    from botheart.ysu import study

    monkeypatch.setattr(settings, 'ysu_owner_channel', 'qqbot:private:owner')
    monkeypatch.setattr(settings, 'ysu_relay_token', 'testing')
    snapshot = {
        'raw': json.dumps({'version': 1, 'exams': [
            {'subject': '高等数学', 'day': '2099-12-19', 'start': '09:00', 'end': '11:00'},
            {'subject': '高等数学', 'day': '2099-12-19', 'start': '09:00', 'end': '11:00'},
            {'subject': '高等数学', 'day': '2099-12-20', 'start': '09:00:15', 'end': '11:00'},
            {'subject': '线性代数', 'day': '2000-01-01', 'start': '09:00', 'end': '11:00'},
            {'subject': '大学物理', 'day': None, 'start': None, 'end': None},
            {'subject': '概率论', 'day': '2099-12-21', 'start': None, 'end': '11:00'},
        ]}),
        'requests': 0,
        'clock': 0,
    }

    async def remote(operation, socket, token):
        assert operation == 'exam-snapshot'
        snapshot['requests'] += 1
        return snapshot['raw']

    monkeypatch.setattr(study, 'query_remote', remote)
    monkeypatch.setattr(study, 'monotonic', lambda: snapshot['clock'])
    return snapshot


async def test_calendar_reads_bot_agenda_for_the_paired_owner(tmp_path, monkeypatch):
    import json
    from botheart.config import settings

    db = DB(tmp_path / 'calendar.db')
    await db.init()
    try:
        owner = await owner_headers(db, 'owner')
        other = await owner_headers(db, 'other')
        channel = 'qqbot:private:owner'
        monkeypatch.setattr(settings, 'ysu_owner_channel', channel)
        personal = {'id': 'p', 'title': '读书', 'starts_at': '2026-12-01T09:00:00+08:00', 'source': 'personal'}
        campus = {'id': 'ysu-exam', 'title': '物理', 'kind': 'exam', 'date': None, 'starts_at': None}
        await db.kv_set(f'agenda:personal:{channel}', json.dumps({'events': {'p': personal}, 'pending': {'x': {}}}))
        await db.kv_set(f'agenda:ysu:{channel}', json.dumps({'status': 'failed', 'updated_at': 42, 'events': [campus]}))
        async with companion_client(db, None) as client:
            path = '/companion/v1/agenda'
            assert (await client.get(path)).status_code == 401
            response = await client.get(path, headers=owner)
            assert response.status_code == 200 and response.headers['Cache-Control'] == 'no-store'
            assert response.json() == {'supports_event_metadata': True, 'supports_agenda_patch': True, 'personal': [personal],
                                       'campus': {'status': 'failed', 'updated_at': 42, 'events': [campus]}}
            assert (await client.get(path, headers=other)).json() == {
                'supports_event_metadata': True, 'supports_agenda_patch': True, 'personal': [], 'campus': None,
            }
            personal['title'] = '写作业'
            await db.kv_set(f'agenda:personal:{channel}', json.dumps({'events': {'p': personal}, 'pending': {}}))
            assert (await client.get(path, headers=owner)).json()['personal'] == [personal]
    finally:
        await db.close()


async def test_calendar_mobile_writes_are_visible_to_bot_and_update_reminders(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from botheart.core.scheduler import SchedulerService
    from botheart.plugins.builtin.agenda import agenda
    from botheart.schemas.message import ChatMessage

    db = DB(tmp_path / 'calendar-write.db')
    await db.init()
    try:
        owner = await owner_headers(db, 'owner')
        other = await owner_headers(db, 'other')
        channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
        scheduler = SchedulerService(db, None)
        msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner', sender_name='本人')

        async def is_owner(message):
            return message.sender_id == 'owner'

        ctx = SimpleNamespace(msg=msg, db=db, scheduler=scheduler, is_owner=is_owner)
        tomorrow = datetime.now(timezone(timedelta(hours=8))).replace(second=0, microsecond=0) + timedelta(days=1)
        body = {'action': 'add', 'id': 'a' * 32, 'title': '写计划', 'starts_at': tomorrow.isoformat(), 'minutes': 15}
        metadata = {'category': '社团活动', 'important': True, 'urgent': False}
        async with companion_client(db, None, scheduler) as client:
            path = '/companion/v1/agenda'
            assert (await client.post(path, json=body)).status_code == 401
            first = await client.post(path, json={**body, 'metadata': metadata}, headers=owner)
            assert first.status_code == 200
            assert (await client.post(path, json={**body, 'metadata': metadata}, headers=owner)).json() == first.json()
            assert (await client.get(path, headers=owner)).json()['personal'][0]['metadata'] == metadata
            assert (await agenda(ctx, 'list'))['events'] == [first.json()['event']]
            reminder, = await scheduler.list_active(channel.key())
            assert reminder['run_at'] == tomorrow.timestamp() - 900
            moved = tomorrow + timedelta(hours=1)
            update = {**body, 'action': 'update', 'starts_at': moved.isoformat()}
            assert (await client.post(path, json=update, headers=other)).status_code == 422
            assert (await client.post(path, json=update, headers=owner)).status_code == 200
            assert (await agenda(ctx, 'list'))['events'][0]['starts_at'] == moved.isoformat()
            assert (await agenda(ctx, 'list'))['events'][0]['metadata'] == metadata
            cleared = {**update, 'metadata': {'category': '工作', 'important': None, 'urgent': None}}
            assert (await client.post(path, json=cleared, headers=owner)).status_code == 200
            assert (await client.get(path, headers=owner)).json()['personal'][0]['metadata'] == cleared['metadata']
            reminder, = await scheduler.list_active(channel.key())
            assert reminder['run_at'] == moved.timestamp() - 900
            snooze_at = moved + timedelta(minutes=30)
            snooze = {'action': 'snooze', 'id': body['id'], 'remind_at': snooze_at.isoformat()}
            result = await client.post(path, json=snooze, headers=owner)
            assert result.status_code == 200
            assert result.json()['event']['starts_at'] == moved.isoformat()
            assert (await client.post(path, json=snooze, headers=owner)).json() == result.json()
            reminder, = await scheduler.list_active(channel.key())
            assert reminder['run_at'] == snooze_at.timestamp()
            complete = {'action': 'complete', 'id': body['id']}
            result = await client.post(path, json=complete, headers=owner)
            assert result.status_code == 200 and result.json()['event']['completed_at']
            assert (await client.post(path, json=complete, headers=owner)).json() == result.json()
            assert await scheduler.list_active(channel.key()) == []
            assert (await agenda(ctx, 'list'))['events'] == []
            async def must_not_dispatch(*args):
                pytest.fail('completed reminder reached the dispatch queue')

            with monkeypatch.context() as patch:
                patch.setattr('botheart.core.scheduler.time.time', lambda: snooze_at.timestamp() + 1)
                patch.setattr(scheduler, '_fire_occurrence', must_not_dispatch)
                await scheduler._fire_due()
            from botheart.plugins.builtin.agenda import personal_reminder_message
            second = {**body, 'id': 'b' * 32, 'title': '实验报告'}
            assert (await client.post(path, json=second, headers=owner)).status_code == 200
            msg.raw_text = '实验报告交了'
            assert '已完成' in await personal_reminder_message(ctx, msg)
            assert (await client.get(path, headers=owner)).json()['personal'][-1]['completed_at']
            assert await scheduler.list_active(channel.key()) == []
            rejected = await client.post(path, json={'action': 'update', 'id': second['id'], 'title': '不应改名'}, headers=owner)
            assert rejected.status_code == 422
            assert (await client.get(path, headers=owner)).json()['personal'][-1]['title'] == second['title']
            assert (await client.post(path, json={'action': 'cancel', 'id': body['id']}, headers=owner)).status_code == 200
            assert (await agenda(ctx, 'list'))['events'] == []
            assert await scheduler.list_active(channel.key()) == []
    finally:
        await db.close()


async def test_calendar_title_edits_keep_cross_day_times_rules_and_qq_snooze(tmp_path):
    from datetime import datetime, timedelta, timezone
    from botheart.core.scheduler import SchedulerService
    from botheart.plugins.builtin.agenda import agenda, personal_reminder_message
    from botheart.schemas.message import ChatMessage

    db = DB(tmp_path / 'calendar-cross-day.db')
    await db.init()
    try:
        owner = await owner_headers(db, 'owner')
        channel = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id='owner')
        scheduler = SchedulerService(db, None)
        msg = ChatMessage(platform=channel.platform, channel=channel, sender_id='owner', sender_name='本人')

        async def is_owner(message):
            return message.sender_id == 'owner'

        ctx = SimpleNamespace(msg=msg, db=db, scheduler=scheduler, is_owner=is_owner)
        start = (datetime.now(timezone(timedelta(hours=8))) + timedelta(days=3)).replace(hour=23, minute=0, second=15, microsecond=0)
        end = start + timedelta(hours=2)
        event_id = 'c' * 32
        rules = [{'from_days_before': 1, 'to_days_before': 1, 'clock': '20:00'}]
        metadata = {'category': '工作', 'important': True, 'urgent': None}
        add = {'action': 'add', 'id': event_id, 'title': '跨日维护', 'starts_at': start.isoformat(),
               'ends_at': end.isoformat(), 'minutes': 15, 'metadata': metadata}
        update = {'action': 'update', 'id': event_id, 'title': '跨日维护（已更新）'}
        async with companion_client(db, None, scheduler) as client:
            path = '/companion/v1/agenda'
            assert (await client.post(path, json=add, headers=owner)).status_code == 200
            msg.raw_text = '给跨日维护设置提前一天的提醒'
            proposal = await agenda(ctx, 'rules', event_id=event_id, reminder_rules=rules)
            msg.raw_text = f"确认日程 {proposal['confirmation']}"
            assert (await agenda(ctx, 'confirm', event_id=proposal['confirmation']))['changed']
            msg.raw_text = '延后提醒 跨日维护 30分钟'
            assert '已延后' in await personal_reminder_message(ctx, msg)
            before = (await client.get(path, headers=owner)).json()['personal'][0]
            before_times = {row['run_at'] for row in await scheduler.list_active(channel.key())}
            assert len(before_times) == 2

            # Released clients send a full form and can retry it while the snooze is live.
            legacy = await client.post(path, json={**add, **update}, headers=owner)
            assert legacy.status_code == 200
            assert legacy.json()['event']['remind_at'] == before['remind_at']
            partial = await client.post(path, json={**update, 'title': '跨日维护（最终）'}, headers=owner)
            assert partial.status_code == 200
            assert partial.json()['event'] == {**before, 'title': '跨日维护（最终）'}
            reminders = await scheduler.list_active(channel.key())
            assert {row['run_at'] for row in reminders} == before_times
            assert all('跨日维护（最终）' in row['content'] for row in reminders)

            # Clearing the fixed lead in a legacy form keeps the configured rules.
            response = await client.post(path, json={**add, **update, 'minutes': None}, headers=owner)
            fixed_cleared = response.json()['event']
            assert fixed_cleared['reminder_rules'] == rules and 'remind_at' not in fixed_cleared
            reminder, = await scheduler.list_active(channel.key())
            assert reminder['run_at'] == (start - timedelta(days=1)).replace(hour=20, second=0).timestamp()

            invalid = await client.post(path, json={**update, 'starts_at': '', 'deadline': True, 'ends_at': None}, headers=owner)
            assert invalid.status_code == 422
            assert (await client.get(path, headers=owner)).json()['personal'] == [fixed_cleared]
            ambiguous = await client.post(path, json={**update, 'clear_reminders': 'yes'}, headers=owner)
            assert ambiguous.status_code == 422
            assert (await client.get(path, headers=owner)).json()['personal'] == [fixed_cleared]
            restored = await client.post(path, json={**update, 'minutes': 15}, headers=owner)
            assert restored.status_code == 200
            msg.raw_text = '延后提醒 跨日维护（已更新） 30分钟'
            assert '已延后' in await personal_reminder_message(ctx, msg)
            assert len(await scheduler.list_active(channel.key())) == 2
            cleared = await client.post(path, json={**update, 'clear_reminders': True}, headers=owner)
            assert cleared.status_code == 200
            assert cleared.json()['event']['reminder_rules'] == []
            assert cleared.json()['event']['minutes'] is None and 'remind_at' not in cleared.json()['event']
            assert await scheduler.list_active(channel.key()) == []
            postponed = await client.post(path, json={**update, 'starts_at': '', 'deadline': True, 'ends_at': None}, headers=owner)
            assert postponed.status_code == 200
            event = postponed.json()['event']
            assert event['starts_at'] is None and event['deadline'] is True and 'ends_at' not in event
    finally:
        await db.close()


async def test_calendar_undated_and_overdue_title_edits_keep_their_existing_schedule(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from botheart.core.scheduler import SchedulerService

    db = DB(tmp_path / 'calendar-undated.db')
    await db.init()
    try:
        owner = await owner_headers(db, 'owner')
        scheduler = SchedulerService(db, None)
        task = {'action': 'add', 'id': 'd' * 32, 'title': '洗衣服', 'deadline': True}
        zone = timezone(timedelta(hours=8))
        start = datetime.now(zone) + timedelta(hours=1)
        timed = {'action': 'add', 'id': 'e' * 32, 'title': '已发生的事', 'starts_at': start.isoformat(), 'minutes': 15}
        async with companion_client(db, None, scheduler) as client:
            path = '/companion/v1/agenda'
            assert (await client.post(path, json=task, headers=owner)).status_code == 200
            renamed = await client.post(path, json={'action': 'update', 'id': task['id'], 'title': '洗衣服和床单'}, headers=owner)
            assert renamed.status_code == 200
            assert renamed.json()['event']['starts_at'] is None
            assert renamed.json()['event']['deadline'] is True
            assert renamed.json()['event']['minutes'] is None
            scheduled = await client.post(path, json={'action': 'update', 'id': task['id'], 'starts_at': start.isoformat()}, headers=owner)
            assert scheduled.status_code == 200
            assert scheduled.json()['event']['starts_at'] == start.isoformat()
            assert scheduled.json()['event']['deadline'] is True

            assert (await client.post(path, json=timed, headers=owner)).status_code == 200
            monkeypatch.setattr('botheart.plugins.builtin.agenda.time', SimpleNamespace(time=lambda: start.timestamp() + 1800))
            event = await client.post(path, json={'action': 'update', 'id': timed['id'], 'title': '补充事项名称'}, headers=owner)
            assert event.status_code == 200
            assert event.json()['event']['starts_at'] == start.isoformat()
            assert event.json()['event']['minutes'] == 15
            assert await scheduler.list_active('qqbot:private:owner') == []
    finally:
        await db.close()


async def test_exam_snapshot_is_shared_between_concurrent_requests(tmp_path, exam_snapshot):
    db = DB(tmp_path / 'exam-cache.db')
    await db.init()
    try:
        headers = await owner_headers(db, 'owner')
        async with companion_client(db, None) as client:
            path = '/companion/v1/exams'
            first, second = await asyncio.gather(client.get(path, headers=headers), client.get(path, headers=headers))
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        assert exam_snapshot['requests'] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_exam_list_keeps_past_and_undated_entries_and_dedupes_stably(tmp_path, exam_snapshot):
    import json
    from datetime import datetime, timezone

    db = DB(tmp_path / 'exams.db')
    await db.init()
    try:
        headers = await owner_headers(db, 'owner')
        async with companion_client(db, None) as client:
            path = '/companion/v1/exams'
            response = await client.get(path, headers=headers)
            assert response.status_code == 200
            assert response.headers['cache-control'] == 'no-store'
            exams = response.json()['exams']
            assert len(exams) == len({exam['id'] for exam in exams}) == 5
            assert all(set(exam) == {'id', 'subject', 'starts_at', 'ends_at'} for exam in exams)
            assert sorted((exam['starts_at'], exam['ends_at']) for exam in exams if exam['subject'] == '高等数学') == [
                (int(datetime(2099, 12, day, 1, 0, second, tzinfo=timezone.utc).timestamp() * 1000),
                 int(datetime(2099, 12, day, 3, tzinfo=timezone.utc).timestamp() * 1000))
                for day, second in ((19, 0), (20, 15))
            ]
            subjects = {exam['subject']: exam for exam in exams}
            assert subjects['线性代数']['starts_at'] == 946688400000
            assert subjects['大学物理']['starts_at'] is subjects['大学物理']['ends_at'] is None
            assert subjects['概率论']['starts_at'] is None
            assert subjects['概率论']['ends_at'] == int(datetime(2099, 12, 21, 3, tzinfo=timezone.utc).timestamp() * 1000)

            reordered = json.loads(exam_snapshot['raw'])
            reordered['exams'].reverse()
            exam_snapshot['raw'] = json.dumps(reordered)
            exam_snapshot['clock'] += 301
            latest = (await client.get(path, headers=headers)).json()['exams']
            assert {exam['id']: exam for exam in latest} == {exam['id']: exam for exam in exams}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_exam_selection_revalidates_and_creates_one_pending_task(tmp_path, exam_snapshot):
    from botheart.ysu import study

    db = DB(tmp_path / 'exam-selection.db')
    await db.init()
    try:
        headers = await owner_headers(db, 'owner')
        async with companion_client(db, None) as client:
            path, legacy_path = '/companion/v1/exams', '/companion/v1/study'
            exams = (await client.get(path, headers=headers)).json()['exams']
            for subject in ('线性代数', '大学物理', '概率论'):
                exam = next(exam for exam in exams if exam['subject'] == subject)
                assert (await client.post(path, headers=headers, json={'id': exam['id']})).status_code == 409
            assert (await client.get(legacy_path, headers=headers)).json() == {'study': None}

            first, second = sorted((exam for exam in exams if exam['subject'] == '高等数学'), key=lambda exam: exam['starts_at'])
            body = {'id': second['id']}
            response, repeated = await asyncio.gather(
                client.post(path, headers=headers, json=body),
                client.post(path, headers=headers, json=body),
            )
            assert response.status_code == 200
            task = response.json()['study']
            assert task == {'id': task['id'], 'subject': second['subject'], 'ends_at': second['starts_at'],
                            'status': 'pending', 'source': 'app'}
            assert repeated.status_code == 200
            assert repeated.json() == response.json()
            assert (await client.post(path, headers=headers, json={'id': first['id']})).status_code == 409
            assert (await client.get(legacy_path, headers=headers)).json() == {'study': task}

            started = await client.post(legacy_path, headers=headers, json={'id': task['id'], 'status': 'started'})
            assert started.json() == {'study': {**task, 'status': 'started'}}
            assert (await client.post(path, headers=headers, json=body)).json() == started.json()
            assert (await client.post(path, headers=headers, json={'id': first['id']})).status_code == 409
            assert (await db.query_one('SELECT COUNT(*) AS n FROM study_tasks'))['n'] == 1

            stopped = await client.post(legacy_path, headers=headers, json={'id': task['id'], 'status': 'stopped'})
            assert stopped.json()['study']['status'] == 'stopped'
            reopened = await client.post(path, headers=headers, json=body)
            assert reopened.status_code == 200
            replacement = reopened.json()['study']
            assert replacement['status'] == 'pending' and replacement['id'] != task['id']
            assert (await client.post(path, headers=headers, json=body)).json() == reopened.json()
            canceled = await client.post(legacy_path, headers=headers, json={'id': replacement['id'], 'status': 'stopped'})
            assert canceled.json()['study']['status'] == 'stopped'

            monkeypatch_time = second['starts_at'] / 1000
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(study, 'time', SimpleNamespace(time=lambda: monkeypatch_time))
                assert (await client.post(path, headers=headers, json=body)).status_code == 409

            exam_snapshot['raw'] = '{"version": 1, "exams": []}'
            exam_snapshot['clock'] += 121
            assert (await client.post(path, headers=headers, json=body)).status_code == 404
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_exam_endpoints_require_configured_owner_before_school_lookup(tmp_path, exam_snapshot):
    db = DB(tmp_path / 'exam-auth.db')
    await db.init()
    try:
        owner = await owner_headers(db, 'owner')
        other = await owner_headers(db, 'other')
        async with companion_client(db, None) as client:
            path = '/companion/v1/exams'
            body = {'id': '0' * 64}
            assert (await client.get(path)).status_code == 401
            assert (await client.post(path, json=body)).status_code == 401
            assert (await client.get(path, headers=other)).status_code == 403
            assert (await client.post(path, headers=other, json=body)).status_code == 403
            assert exam_snapshot['requests'] == 0

            await db.execute("UPDATE bindings SET is_owner=0 WHERE external_id='owner'")
            assert (await client.get(path, headers=owner)).status_code == 401
            assert (await client.post(path, headers=owner, json=body)).status_code == 401
            assert exam_snapshot['requests'] == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_exam_endpoints_report_school_lookup_failure(tmp_path, exam_snapshot):
    db = DB(tmp_path / 'exam-error.db')
    await db.init()
    try:
        owner = await owner_headers(db, 'owner')
        async with companion_client(db, None) as client:
            exam_snapshot['raw'] = '燕大查询服务暂不可用，请稍后再试。'
            path = '/companion/v1/exams'
            assert (await client.get(path, headers=owner)).status_code == 503
            assert (await client.post(path, headers=owner, json={'id': '0' * 64})).status_code == 503
            assert (await client.get('/companion/v1/study', headers=owner)).json() == {'study': None}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_usage_report_requests_succeeds_with_device_id_and_ysu_login_resumes_auth(tmp_path, monkeypatch):
    from botheart.config import settings
    from botheart.plugins.builtin import ysu as ysu_plugin
    from botheart.web import companion as companion_mod

    db = DB(tmp_path / 'batch-a-regression.db')
    await db.init()
    try:
        headers = await owner_headers(db, 'owner')
        monkeypatch.setattr(settings, 'ysu_owner_channel', 'qqbot:private:owner')
        ysu_plugin._auth_paused = True

        async def fake_login_remote(_sock, _tok, _sub):
            return {'state': 'ready'}

        monkeypatch.setattr(companion_mod, 'login_remote', fake_login_remote)
        async with companion_client(db, None) as client:
            req = await client.get('/companion/v1/usage-report-requests', headers=headers)
            assert req.status_code == 200
            login_resp = await client.get('/companion/v1/ysu/login', headers=headers)
            assert login_resp.status_code == 200
            assert login_resp.json()['state'] == 'ready'
            assert ysu_plugin._auth_paused is False
    finally:
        ysu_plugin._auth_paused = False
        await db.close()


@pytest.mark.asyncio
async def test_companion_chat_stream_emits_ndjson_events_and_receipt(tmp_path):
    import json

    db = DB(tmp_path / 'stream.db')
    await db.init()
    try:
        headers = await owner_headers(db, 'owner')

        async def streaming_handler(channel, person_id, text, *, receipt=None, paired_qq=None, on_chunk=None):
            assert text == '你好呀'
            assert on_chunk is not None
            if receipt is not None:
                await receipt.record('accepted')
            await on_chunk('status', '正在调用工具…')
            await on_chunk('delta', '你好')
            await on_chunk('delta', '，我在。')
            return '你好，我在。'

        async with companion_client(db, streaming_handler) as client:
            meta = (await client.get('/companion/v1/messages', headers=headers)).json()
            assert meta['supports_streaming'] is True

            req_id = str(uuid4())
            resp = await client.post(
                '/companion/v1/chat/stream',
                headers=headers,
                json={'text': '你好呀', 'request_id': req_id},
            )
            assert resp.status_code == 200
            assert resp.headers['content-type'].startswith('application/x-ndjson')
            events = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
            assert events[0] == {'type': 'status', 'text': '正在调用工具…'}
            assert events[1] == {'type': 'delta', 'text': '你好'}
            assert events[2] == {'type': 'delta', 'text': '，我在。'}
            assert events[-1]['type'] == 'done'
            assert events[-1]['reply'] == '你好，我在。'
            assert events[-1]['receipt'] == {'request_id': req_id, 'status': 'completed'}

            # Duplicate request_id returns cached receipt status immediately in done event
            dup = await client.post(
                '/companion/v1/chat/stream',
                headers=headers,
                json={'text': '你好呀', 'request_id': req_id},
            )
            assert dup.status_code == 200
            dup_events = [json.loads(line) for line in dup.text.splitlines() if line.strip()]
            assert dup_events == [{'type': 'done', 'receipt': {'request_id': req_id, 'status': 'completed'}}]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_companion_chat_stream_cancel_settles_partial_reply_and_receipt(tmp_path):
    import json

    db = DB(tmp_path / 'stream-cancel.db')
    await db.init()
    try:
        headers = await owner_headers(db, 'owner')
        first_chunk_sent = asyncio.Event()
        cancelled_seen = asyncio.Event()

        async def slow_handler(channel, person_id, text, *, receipt=None, paired_qq=None, on_chunk=None):
            if receipt is not None:
                await db.execute(
                    "INSERT INTO messages(id,channel_key,role,content,ts) VALUES(?,?,'user',?,1.0)",
                    (receipt.request_id, channel.key(), text),
                )
                await receipt.record('accepted')
            await on_chunk('delta', '说到一半')
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled_seen.set()
                raise
            return '说到一半后面'

        app = FastAPI()
        app.include_router(companion_router(db, SimpleNamespace(handle_companion=slow_handler)))
        req_id = str(uuid4())
        body_bytes = json.dumps({'text': '讲个长故事', 'request_id': req_id}).encode()
        sent_body = False
        chunks: list[bytes] = []

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {'type': 'http.request', 'body': body_bytes, 'more_body': False}
            await first_chunk_sent.wait()
            return {'type': 'http.disconnect'}

        async def send(message):
            if message['type'] == 'http.response.body' and message.get('body'):
                chunks.append(message['body'])
                first_chunk_sent.set()

        scope = {
            'type': 'http',
            'asgi': {'version': '3.0'},
            'http_version': '1.1',
            'method': 'POST',
            'scheme': 'https',
            'path': '/companion/v1/chat/stream',
            'raw_path': b'/companion/v1/chat/stream',
            'query_string': b'',
            'headers': [
                (b'authorization', headers['Authorization'].encode()),
                (b'content-type', b'application/json'),
            ],
            'client': ('127.0.0.1', 12345),
            'server': ('example.invalid', 443),
        }
        await app(scope, receive, send)
        assert cancelled_seen.is_set()
        assert json.loads(chunks[0].decode().strip()) == {'type': 'delta', 'text': '说到一半'}

        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://example.invalid') as client:
            check = (
                await client.get('/companion/v1/messages', headers={**headers, 'X-BotHeart-Request-Id': req_id})
            ).json()
            assert check['receipt'] == {'request_id': req_id, 'status': 'completed'}
            contents = [m['content'] for m in check['messages']]
            assert '讲个长故事' in contents
            assert '说到一半' in contents
    finally:
        await db.close()
