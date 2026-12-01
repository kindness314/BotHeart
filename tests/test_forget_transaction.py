from httpx import ASGITransport, AsyncClient

from botheart.config import Settings
from botheart.core.db import DB
from botheart.memory import MemoryStore, VectorStore
from botheart.schemas.memory import MemoryEntry
from botheart.web import WebDeps, api, create_web_app


async def test_forget_rolls_back_source_and_memory_when_derived_cleanup_fails(tmp_path, monkeypatch):
    db = DB(tmp_path / 'fixture.sqlite3')
    await db.init()
    private_config = Settings(admin_token='fixture-forget-access', _env_file=None)
    channel = 'qq:private:fixture'
    app = create_web_app(WebDeps(db=db, llm=None, settings=private_config, memory=MemoryStore(
        db, VectorStore('fixture', 'http://127.0.0.1:1', lambda _: None),
    )))
    store = MemoryStore(db, VectorStore('fixture', 'http://127.0.0.1:1', lambda _: None))
    await db.execute('INSERT INTO messages(id,channel_key,role,content,ts) VALUES (?,?,?,?,?)',
                     ('test-message', channel, 'user', '供删除的合成原文', 1))
    memory = await store.add(MemoryEntry(content='记忆', source_message_id='test-message', source_channel=channel))
    original = api.forget_continuity

    async def fail(*_args):
        raise RuntimeError('fixture failure after deleting the source')

    try:
        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                               base_url='http://test', headers={'Authorization': 'Bearer fixture-forget-access'}) as client:
            requested = {'channel_key': channel, 'message_ids': ['test-message']}
            monkeypatch.setattr(api, 'forget_continuity', fail)
            assert (await client.post('/api/forget', json=requested)).status_code == 500
            assert await db.query_one("SELECT id FROM messages WHERE id='test-message'")
            assert await store.get(memory.id) is not None
            monkeypatch.setattr(api, 'forget_continuity', original)
            assert (await client.post('/api/forget', json=requested)).json()['messages'] == 1
            assert await store.get(memory.id) is None
    finally:
        await db.close()
