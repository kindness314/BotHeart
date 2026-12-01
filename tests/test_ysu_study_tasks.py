import asyncio

import pytest

from botheart.config import settings
from botheart.core.db import DB
from botheart.ysu.study import StudyConflict, StudyTasks


@pytest.mark.asyncio
async def test_reselecting_superseded_exam_archives_previous_task(tmp_path, monkeypatch):
    owner = 'owner'
    channel = 'qqbot:private:owner'
    request = 'exam:a'
    ends_at = 4102444800000
    monkeypatch.setattr(settings, 'ysu_owner_channel', channel)
    db = DB(tmp_path / 'study.db')
    await db.init()
    try:
        await db.execute("INSERT INTO persons(id,name) VALUES('owner','本人')")
        await db.execute(
            "INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qqbot','owner','owner',1)"
        )
        tasks = StudyTasks(db)

        async def select_exam():
            return await tasks.create(owner, channel, 'app', request, '高等数学', ends_at, exclusive=True)

        original = await select_exam()
        newer = await tasks.create(owner, channel, 'qq', 'message-b', '大学物理', ends_at)
        for next_status in ('started', 'stopped'):
            with pytest.raises(StudyConflict):
                await select_exam()
            assert await tasks.by_request(owner, channel, 'app', request) == original
            async with db.transaction():
                assert await tasks.acknowledge(owner, channel, newer['id'], next_status) == {
                    **newer, 'status': next_status,
                }

        replacement, duplicate = await asyncio.gather(select_exam(), select_exam())
        assert replacement == duplicate
        assert replacement['id'] != original['id']
        assert replacement == {**original, 'id': replacement['id']}
        assert await tasks.by_request(owner, channel, 'app', request) == replacement
        assert await tasks.by_request(owner, channel, 'app', f'{request}#{original["id"]}') == original
        assert await tasks.current(owner, channel) == replacement
        async with db.transaction():
            assert await tasks.acknowledge(owner, channel, original['id'], 'started') is None
    finally:
        await db.close()
