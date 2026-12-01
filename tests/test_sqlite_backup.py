from datetime import date

from botheart.core.db import DB


async def test_daily_snapshot_is_restorable_and_keeps_its_first_version(tmp_path):
    primary = DB(tmp_path / 'primary.sqlite3')
    await primary.init()
    try:
        await primary.kv_set('fixture', 'at backup time')
        snapshot = await primary.backup_daily(tmp_path / 'snapshots', day=date(2030, 1, 1))
        await primary.kv_set('fixture', 'after backup')
        assert await primary.backup_daily(tmp_path / 'snapshots', day=date(2030, 1, 1)) == snapshot
        restored = DB(snapshot)
        await restored.init()
        try:
            assert await restored.kv_get('fixture') == 'at backup time'
            check = await restored.query_one('PRAGMA quick_check')
            assert check['quick_check'] == 'ok'
        finally:
            await restored.close()
        snapshots = tmp_path / 'snapshots'
        unrelated = snapshots / 'operator-copy.sqlite3'
        unrelated.touch()
        for day in range(2, 9):
            await primary.backup_daily(snapshots, day=date(2030, 1, day))
        assert len(list(snapshots.glob('botheart-*.sqlite3'))) == 7
        assert not snapshot.exists() and unrelated.exists()
    finally:
        await primary.close()


async def test_panel_export_includes_persistent_tables_and_excludes_device_secrets(tmp_path, monkeypatch):
    from uuid import uuid4

    from httpx import ASGITransport, AsyncClient

    from botheart.config import settings
    from botheart.identity.companion import CompanionDevices
    from botheart.main import create_app

    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    monkeypatch.setattr(settings, 'admin_token', 'local-test-admin-token')
    monkeypatch.setattr(settings, 'sandbox_enabled', False)
    monkeypatch.setattr(settings, 'napcat_enabled', False)
    monkeypatch.setattr(settings, 'llm_mock', True)
    monkeypatch.setattr(settings, 'owner_binding', 'qqbot:integration-owner')
    db = DB(tmp_path / 'botheart.db')
    await db.init()
    try:
        await db.execute("INSERT INTO approvals(id,tool_name) VALUES('fixture','calculate')")
        await db.execute("INSERT INTO scheduled_tasks(id,channel_key,kind,content) VALUES('fixture','qq:private:fixture','once','测试提醒')")
        await db.execute("INSERT INTO persons(id,name) VALUES('fixture','快照人物')")
        await db.execute("INSERT INTO person_profiles(person_id,summary) VALUES('fixture','快照画像')")
        await db.execute("INSERT INTO memories(id,person_id,kind,content) VALUES('fixture','fixture','semantic','快照记忆')")
        await db.execute("INSERT INTO messages(id,channel_key,role,content) VALUES('fixture','qq:private:fixture','user','快照原文')")
        await db.execute("INSERT INTO companion_devices(token_hash,channel_id,person_id,platform,account,id) "
                         "VALUES('fixture-secret','fixture','fixture','qq','fixture','fixture')")
        app = create_app()
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
                assert (await client.get('/api/status')).status_code == 401
                static = await client.get('/static/app.js')
                assert static.status_code == 200 and 'javascript' in static.headers['content-type']
                assert "object-src 'none'" in static.headers['content-security-policy']
                headers = {'Authorization': 'Bearer ' + settings.admin_token}
                response = await client.get('/api/export', headers=headers)
                snapshot = await client.get('/api/export/sqlite', headers=headers)
                denied = await client.post('/api/backup')
                assert denied.status_code == 401
                persisted = await client.post('/api/backup', headers=headers)
                assert persisted.status_code == 200
                assert persisted.json() == {'file': 'botheart-manual.sqlite3'}
                assert (tmp_path / 'backups' / persisted.json()['file']).is_file()
                assert (await client.get('/api/status', headers=headers)).status_code == 200
                app_db = app.state.ctx.db
                code = await CompanionDevices(app_db).issue('qqbot', 'integration-owner')
                pair = await client.post('/companion/v1/pair', json={'code': code})
                assert pair.status_code == 200
                request_id = str(uuid4())
                reply = await client.post('/companion/v1/chat',
                                          headers={'Authorization': 'Bearer ' + pair.json()['token']},
                                          json={'text': '应用装配测试', 'request_id': request_id})
                assert reply.status_code == 200 and reply.json()['reply']
                receipt = await app_db.query_one('SELECT status FROM companion_receipts WHERE request_id=?', (request_id,))
                assert receipt == {'status': 'completed'}
        assert app.state.ctx.db._conn is None
        assert response.status_code == 200
        payload = response.json()
        assert payload['approvals'][0]['id'] == payload['scheduled_tasks'][0]['id'] == 'fixture'
        assert payload['complete'] is True
        assert 'companion_devices' not in payload and 'fixture-secret' not in response.text
        assert response.headers['cache-control'] == 'no-store'
        assert snapshot.status_code == 200 and snapshot.headers['cache-control'] == 'no-store'
        assert not list(tmp_path.glob('export-*.sqlite3'))
        recovered = tmp_path / 'recovered.sqlite3'
        recovered.write_bytes(snapshot.content)
        restored = DB(recovered)
        await restored.init()
        try:
            assert await restored.query_one("SELECT tool_name FROM approvals WHERE id='fixture'") == {'tool_name': 'calculate'}
            assert await restored.query_one("SELECT content FROM messages WHERE id='fixture'") == {'content': '快照原文'}
            assert await restored.query_one("SELECT content FROM memories WHERE id='fixture'") == {'content': '快照记忆'}
            assert await restored.query_one("SELECT summary FROM person_profiles WHERE person_id='fixture'") == {'summary': '快照画像'}
        finally:
            await restored.close()
    finally:
        await db.close()
