import json
from types import SimpleNamespace

from botheart.config import settings
from botheart.plugins.builtin.autonomous_reading import _autonomous_reading


async def test_non_owner_cannot_request_reflection_but_can_read(monkeypatch):
    monkeypatch.setattr(settings, 'reading_enabled', True)
    calls = []

    async def is_owner(_):
        return False

    async def list_viewpoints(*_, **__):
        calls.append('read')
        return []

    work = SimpleNamespace(id='fixture', title='测试作品', author='测试作者')
    service = SimpleNamespace(catalog={'fixture': work}, store=SimpleNamespace(list_viewpoints=list_viewpoints))
    context = SimpleNamespace(msg=object(), is_owner=is_owner, orchestrator=SimpleNamespace(reading=service))
    rejected = json.loads(await _autonomous_reading(context, 'reflect', 'fixture', 'viewpoints'))
    assert '仅拥有者' in rejected['error'] and not calls
    await _autonomous_reading(context, 'read', 'fixture', 'viewpoints')
    assert calls == ['read']


async def test_task_detail_for_member_excludes_internal_account_and_channel_ids(monkeypatch):
    from botheart.plugins.builtin import tasks

    async def get(_):
        return {'id': 'T-0001', 'title': '共享任务', 'assignee_person_id': 'someone-else',
                'created_by': 'creator-id', 'source_channel': 'another-group', 'source_message_id': 'message-id'}

    async def events(*_, **__):
        return [{'action': 'create', 'actor_id': 'creator-id', 'actor_name': '显示名', 'created_at': 1}]

    async def store(_):
        return SimpleNamespace(get=get, events=events)

    async def is_owner(_):
        return False

    monkeypatch.setattr(tasks, '_store', store)
    context = SimpleNamespace(msg=object(), is_owner=is_owner, is_owner_fn=is_owner)
    response = await tasks._detail(context, 'T-0001', mode='data')
    body = json.loads(response)
    assert body['task']['title'] == '共享任务'
    assert all(value not in response for value in ('someone-else', 'creator-id', 'another-group', 'message-id'))
