from httpx import ASGITransport, AsyncClient


async def test_companion_rejects_oversized_chunked_body(tmp_path, monkeypatch):
    from botheart.config import settings

    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    from botheart.main import create_app

    async def chunks():
        yield b'{"code":"'
        yield b'a' * (64 * 1024)
        yield b'"}'

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post('/companion/v1/pair', content=chunks(),
                                     headers={'Content-Type': 'application/json'})
    assert response.status_code == 413


async def test_management_schema_is_not_public(tmp_path, monkeypatch):
    from botheart.config import settings

    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    from botheart.main import create_app

    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url='http://test') as client:
        for path in ('/openapi.json', '/docs', '/redoc'):
            assert (await client.get(path)).status_code == 404


async def test_pairing_attempts_are_bounded_per_source(tmp_path):
    from fastapi import FastAPI

    from botheart.core.db import DB
    from botheart.web.companion import companion_router

    db = DB(tmp_path / 'pairing.sqlite3')
    await db.init()
    try:
        app = FastAPI()
        app.include_router(companion_router(db, None))
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            for _ in range(10):
                response = await client.post('/companion/v1/pair', json={'code': 'invalid-fixture'})
                assert response.status_code == 401
            response = await client.post('/companion/v1/pair', json={'code': 'invalid-fixture'})
            assert response.status_code == 429
            assert int(response.headers['Retry-After']) > 0
    finally:
        await db.close()


async def test_panel_caps_unauthenticated_upload_before_validation(tmp_path, monkeypatch):
    from botheart.config import settings
    from botheart.main import create_app

    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    monkeypatch.setattr(settings, 'admin_token', 'test-panel-token-with-length')
    body = {'text': 'a' * (64 * 1024)}
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url='http://test') as client:
        unauthenticated = await client.put('/api/settings', json=body)
        authenticated = await client.put('/api/settings', json=body,
                                         headers={'Authorization': 'Bearer ' + settings.admin_token})
    assert unauthenticated.status_code == 413
    assert authenticated.status_code != 413
