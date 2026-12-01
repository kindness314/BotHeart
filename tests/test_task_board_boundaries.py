import asyncio
import json
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image, ImageFont

from botheart.core.db import DB
from botheart.plugins.base import PluginContext
from botheart.plugins.builtin import tasks as commands
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, OutgoingMessage, Platform
from botheart.tasks import TaskStore
from botheart.tasks.image import render_task_group


@pytest.fixture
async def store(tmp_path):
    db = DB(tmp_path / 'tasks.sqlite3')
    await db.init()
    store = TaskStore(db)
    await store.init()
    try:
        yield store
    finally:
        await db.close()


def make_context(store, *, platform=Platform.CONSOLE, channel_id='board', owner=False, adapter=None):
    async def is_owner(_msg):
        return owner

    ctx = PluginContext(bus=None, db=store.db, llm=None, adapters={platform: adapter},
                        memory_store=None, tasks=store)
    ctx.msg = ChatMessage(platform=platform, channel=ChatChannel(
        platform=platform, channel_type=ChannelType.GROUP, channel_id=channel_id,
    ), sender_id='viewer', sender_name='查看者')
    ctx.is_owner_fn = is_owner
    return ctx


def test_render_rejects_board_limits_before_allocating_canvas(tmp_path, monkeypatch):
    font_path = tmp_path / 'board.ttf'
    font_path.write_bytes(ImageFont.load_default().path.getvalue())
    task = {'id': 'T-0001', 'status': 'todo', 'title': 'An open task'}
    stats = {'total': 41, 'counts': {'todo': 41}, 'assigned': 0, 'unassigned': 41, 'overdue': 0}
    options = {'project': 'Board', 'title': 'Open', 'font_path': font_path}
    with Image.open(BytesIO(render_task_group(stats, [task], page_label='第 1/2 张', **options))) as png:
        assert png.width == 1000 and png.height < 12000

    def reject_canvas(*args, **kwargs):
        pytest.fail('oversized input reached canvas allocation')

    monkeypatch.setattr(Image, 'new', reject_canvas)
    with pytest.raises(ValueError):
        render_task_group(stats, [task] * 41, **options)
    with pytest.raises(ValueError):
        render_task_group(stats, [dict(task, title='line\n' * 400)], **options)


async def test_board_caps_sends_and_continues_from_next_image_page(store, monkeypatch):
    from botheart.tasks import image

    await store.db.execute_many(
        'INSERT INTO tasks(id, title, created_at, updated_at, tags_json) VALUES(?,?,0,0,?)',
        [(f'T-{n:04d}', f'Project task {n}', '["Project","Project:A1.1"]') for n in range(1, 242)],
    )
    first = []
    second = []
    active = first

    def render(stats, tasks, *, project, page_label=None, **kwargs):
        active.append((project, stats['total'], page_label, [task['id'] for task in tasks]))
        return b'fixture-image'

    async def send(channel, segments):
        return OutgoingMessage(channel=channel, segments=segments)

    monkeypatch.setattr(image, 'render_task_group', render)
    now = 100.0
    monkeypatch.setattr(commands, 'monotonic', lambda: now)
    monkeypatch.setattr(commands, '_image_requests', {})
    ctx = make_context(store, platform=Platform.QQBOT, channel_id='large', adapter=SimpleNamespace(send=send))
    result = await commands.cmd_board(ctx, ctx.msg, '')
    assert len(first) == 6
    assert all(project == 'Project' and total == 241 and len(ids) == 40 for project, total, _, ids in first)
    assert first[0][2] == '第 1/7 张' and first[5][2] == '第 6/7 张'
    assert [tid for _, _, _, ids in first for tid in ids] == [f'T-{n:04d}' for n in range(1, 241)]
    assert '剩余 1 条' in result and '/任务板 2' in result
    text = await commands.cmd_board(ctx, ctx.msg, '')
    assert '等待 60 秒' in text and 'T-0001' in text and len(first) == 6

    retry = json.loads(await commands.tool_list(ctx, status='all', page=2, mode='display'))
    assert retry['retry'] is False and len(first) == 6

    active = second
    other = make_context(store, platform=Platform.QQBOT, channel_id='next-room', adapter=SimpleNamespace(send=send))
    result = json.loads(await commands.tool_list(other, status='all', page=2, mode='display'))
    assert 'display_text' in result and second == [('Project', 241, '第 7/7 张', ['T-0241'])]

    second.clear()
    now += 60
    assert '任务板图片已发送' in await commands.cmd_board(ctx, ctx.msg, '2')
    assert second == [('Project', 241, '第 7/7 张', ['T-0241'])]


async def test_member_quota_is_shared_by_commands_and_tools_under_concurrent_creation(store):
    ctx = make_context(store)
    for index in range(19):
        assert '已登记' in await commands.cmd_task(ctx, ctx.msg, f'添加 任务 {index}')
    results = await asyncio.gather(
        commands.cmd_task(ctx, ctx.msg, '添加 命令任务'),
        commands.tool_create(ctx, '工具任务'),
    )
    assert sum('已登记' in result for result in results) == 1
    assert sum('20' in result and '上限' in result for result in results) == 1
    assert await store.count_tasks() == 20

    assert (await store.update_status('T-0001', 'done', 'owner', '主人', is_owner=True))[0]
    assert '已登记' in await commands.tool_create(ctx, '关闭任务释放配额')

    owner_ctx = make_context(store, owner=True)
    assert '已登记' in await commands.tool_create(owner_ctx, '拥有者仍可登记')
    assert await store.count_tasks() == 22


async def test_member_cannot_reopen_a_task_above_the_open_quota(store):
    ctx = make_context(store)
    done = await store.create('已完成任务', status='done', assignee='console:viewer', created_by='console:viewer')
    await store.db.execute_many(
        'INSERT INTO tasks(id, title, created_at, updated_at, created_by) VALUES(?,?,0,0,?)',
        [(f'T-{index:04d}', '未完成任务', 'console:viewer') for index in range(100, 120)],
    )
    response = await commands.tool_update_status(ctx, done['id'], 'in_progress')
    assert '20' in response and '上限' in response
    assert (await store.get(done['id']))['status'] == 'done'


async def test_create_bounds_stored_title_and_description(store):
    task = await store.create('标' * 201, description='描' * 4001)
    assert task['title'] == '标' * 200 and task['description'] == '描' * 4000
    assert (await store.events(task['id']))[0]['detail'] == '标' * 200


async def test_member_reads_hide_other_conversation_personnel_across_output_modes(store, monkeypatch):
    from botheart.tasks import image

    ctx = make_context(store)
    task = await store.create(
        '共享任务', assignee='人员显示名', created_by='creator-id', created_by_name='创建者显示名',
        source_channel='qqbot:group:private-board', source_message_id='private-message',
    )
    await store.assign(task['id'], 'qq:private-account', 'owner-id', '指派者显示名')
    own = await store.create('自己负责', assignee='console:viewer', source_channel='qqbot:group:private-board')
    local = await store.create('本会话任务', assignee='公开显示名', source_channel=ctx.msg.channel.key())
    responses = [await commands.tool_list(ctx), await commands.tool_list(ctx, mode='display'),
                 await commands.tool_detail(ctx, task['id']), await commands.cmd_detail(ctx, ctx.msg, task['id'])]
    for response in responses:
        for private in ('private-account', 'creator-id', 'owner-id', 'private-board', 'private-message',
                        '创建者显示名', '指派者显示名'):
            assert private not in response
        assert '共享任务' in response
    member_rows = {row['id']: row for row in json.loads(responses[0])['tasks']}
    assert member_rows[own['id']]['assignee_person_id'] == 'console:viewer'
    assert 'assignee_person_id' not in member_rows[task['id']]
    assert member_rows[local['id']]['assignee_name'] == '公开显示名'
    assert '公开显示名' in responses[1]

    shown = []

    def render(stats, tasks, **kwargs):
        shown.extend(tasks)
        return b'fixture-image'

    async def send(channel, segments):
        return OutgoingMessage(channel=channel, segments=segments)

    monkeypatch.setattr(image, 'render_task_group', render)
    qq_ctx = make_context(store, platform=Platform.QQ, channel_id='redacted', adapter=SimpleNamespace(send=send))
    await commands.cmd_board(qq_ctx, qq_ctx.msg, '')
    assert shown and 'private-account' not in repr(shown)
    assert 'private-board' not in repr(shown)

    owner = make_context(store, owner=True)
    detail = json.loads(await commands.tool_detail(owner, task['id']))
    assert detail['task']['source_message_id'] == 'private-message'
    assert detail['task']['assignee_person_id'] == 'qq:private-account'
    assert detail['events'][0]['actor_name'] == '指派者显示名'


async def test_board_stops_after_first_uncertain_image_receipt(store, monkeypatch):
    from botheart.tasks import image

    await store.db.execute_many(
        'INSERT INTO tasks(id, title, created_at, updated_at, tags_json) VALUES(?,?,0,0,?)',
        [('T-0001', 'A first', '["A","A:X1.1"]'), ('T-0002', 'B second', '["B","B:X1.1"]'),
         ('T-0003', 'C third', '["C","C:X1.1"]')],
    )
    sent = []

    async def send(channel, segments):
        sent.append(channel.key())
        return OutgoingMessage(channel=channel, segments=segments, delivery_uncertain=len(sent) == 2)

    monkeypatch.setattr(image, 'render_task_group', lambda *args, **kwargs: b'fixture-image')
    ctx = make_context(store, platform=Platform.QQBOT, channel_id='uncertain', adapter=SimpleNamespace(send=send))
    result = json.loads(await commands.tool_list(ctx, mode='display'))
    assert result['retry'] is False
    assert '已确认项目：A' in result['error'] and '失败项目：B' in result['error']
    assert sent == [ctx.msg.channel.key()] * 2


async def test_task_setup_keeps_the_store_usable_when_board_export_fails(store, tmp_path):
    blocked_path = tmp_path / 'existing-file'
    blocked_path.write_text('fixture', encoding='utf-8')
    store.board_path = blocked_path / 'BOARD.md'
    ctx = make_context(store)
    await commands.setup(ctx)
    assert '已登记' in await commands.tool_create(ctx, '数据库仍可登记')
