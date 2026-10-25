"""真实世界叙事聚合 API：只返回数据库事实，不推断亲密度。"""

import asyncio
from datetime import datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient

from botheart.config import settings
from botheart.web.api import WebDeps, create_api_router


def _client(db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "admin_token", "testtoken")
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    app = FastAPI()
    app.include_router(create_api_router(WebDeps(db=db, llm=None)))
    client = TestClient(app)
    client.headers["Authorization"] = "Bearer testtoken"
    return client


def test_story_facts_aggregate_real_activity(db, monkeypatch, tmp_path):
    """活跃天数只算用户消息；偏好来自画像，修正来自有效 superseded 记忆。"""
    client = _client(db, monkeypatch, tmp_path)
    empty = client.get("/api/story")
    assert empty.status_code == 200
    assert empty.json() == {
        "memoryCount": 0,
        "sessionCount": 0,
        "personCount": 0,
        "activeDays": 0,
        "preferenceCount": 0,
        "correctionCount": 0,
    }

    async def seed():
        await db.execute("INSERT INTO persons(id, name, created_at) VALUES ('p1', '小明', 1)")
        await db.execute(
            "INSERT INTO channels(key, platform, channel_type, channel_id, last_active) "
            "VALUES ('c1', 'console', 'private', 'console', 2)"
        )
        messages = [
            ("m1", "user", "第一天", datetime(2026, 1, 1, 8).timestamp()),
            ("m2", "user", "同日重复", datetime(2026, 1, 1, 20).timestamp()),
            ("m3", "assistant", "机器人不计活跃日", datetime(2026, 1, 3, 8).timestamp()),
            ("m4", "user", "第二天", datetime(2026, 1, 2, 8).timestamp()),
        ]
        for mid, role, content, ts in messages:
            await db.execute(
                "INSERT INTO messages(id, channel_key, role, content, ts) VALUES (?, 'c1', ?, ?, ?)",
                (mid, role, content, ts),
            )
        await db.execute(
            "INSERT INTO memories(id, person_id, kind, content, status, supersedes_id) "
            "VALUES ('mem1', 'p1', 'semantic', '喜欢茶', 'active', '')"
        )
        await db.execute(
            "INSERT INTO memories(id, person_id, kind, content, status, supersedes_id) "
            "VALUES ('mem2', 'p1', 'semantic', '改为喝咖啡', 'active', 'mem1')"
        )
        await db.execute(
            "INSERT INTO memories(id, person_id, kind, content, status) "
            "VALUES ('deleted', 'p1', 'semantic', '已删除', 'deleted')"
        )
        await db.execute(
            "INSERT INTO person_profiles(person_id, profile_json) VALUES (?, ?)",
            ("p1", '{"preferences":["茶","咖啡"],"relationships":[]}'),
        )

    asyncio.run(seed())
    response = client.get("/api/story")
    assert response.status_code == 200
    assert response.json() == {
        "memoryCount": 2,
        "sessionCount": 1,
        "personCount": 1,
        "activeDays": 2,
        "preferenceCount": 2,
        "correctionCount": 1,
    }
