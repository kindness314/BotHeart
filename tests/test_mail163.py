import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from botheart import mail163 as imap
from botheart.core.db import DB
from botheart.core.scheduler import SchedulerService
from botheart.plugins.builtin import mail163
from botheart.plugins.builtin.agenda import read_personal_agenda
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform


def mail_header(sequence, uid, literal):
    metadata = f'{sequence} (UID {uid} BODY[HEADER.FIELDS (FROM SUBJECT)]<0> {{{len(literal)}}}'.encode()
    return [(metadata, literal), b')']


class Provider:
    capabilities = ('IMAP4REV1', 'ID')

    def __init__(self):
        self.commands = []
        self.validity = b'42'
        self.available = True
        self.headers = mail_header(1, 900, b'From: Colleague <colleague@example.org>\r\nSubject: Please reply\r\n'
                                   b'Message-ID: <root@example.org>\r\n\r\n')

    def login(self, username, password):
        self.commands.append(('LOGIN', username))
        assert password == 'test-code'
        return 'OK', [b'logged in']

    def xatom(self, name, data):
        self.commands.append((name, data))
        return 'OK', [b'identified']

    def select(self, folder, readonly=False):
        self.commands.append(('EXAMINE' if readonly else 'SELECT', folder))
        return 'OK', [str(len(self.headers) // 2).encode()]

    def response(self, name):
        assert name == 'UIDVALIDITY'
        return name, [self.validity]

    def fetch(self, sequence, query):
        self.commands.append(('FETCH', sequence, query))
        if not self.available:
            return 'NO', [b'private failure detail']
        start, end = (int(value) for value in sequence.split(':'))
        return 'OK', self.headers[(start - 1) * 2:end * 2]

    def uid(self, command, uid, query):
        self.commands.append(('UID', command, uid, query))
        if 'HEADER.FIELDS' in query:
            return 'OK', self.headers[:2] if uid == '900' else [None]
        body = b'Subject: Hello\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\nRead only.'
        return 'OK', [(f'1 (BODY[]<0> {{{len(body)}}}'.encode(), body), b' UID 900)']

    def logout(self):
        self.commands.append(('LOGOUT',))
        return 'BYE', [b'closed']


@pytest.fixture
def provider(monkeypatch):
    service = Provider()

    def create(host, port, *, ssl_context, timeout):
        assert (host, port) == (f'imap.{163}.com', 993)
        assert ssl_context.check_hostname
        assert timeout > 0
        return service

    monkeypatch.setattr(imap, '_IMAP', create)
    monkeypatch.setenv('BOTHEART_MAIL163_OWNER_CHANNEL', 'qq:private:12345')
    monkeypatch.setenv('BOTHEART_MAIL163_USERNAME', f'owner@{163}.com')
    monkeypatch.setenv('BOTHEART_MAIL163_AUTH_CODE', 'test-code')
    monkeypatch.delenv('BOTHEART_MAIL163_AUTH_CODE_FILE', raising=False)
    monkeypatch.delenv('BOTHEART_MAIL163_SENT_FOLDER', raising=False)
    return service


def test_imap_uses_readonly_selection_and_bounded_uid_peek(provider):
    with imap.connect(imap.configured_account()) as mailbox:
        header, = mailbox.recent()
        assert header.subject == 'Please reply'
        opened = mailbox.message(header.reference, include_body=True)
    assert opened.body == 'Read only.'
    assert [c[0] for c in provider.commands] == ['LOGIN', 'ID', 'EXAMINE', 'FETCH', 'EXAMINE', 'UID', 'LOGOUT']
    assert provider.commands[1] == ('ID', '("name" "BotHeart" "version" "1.0")')
    assert provider.commands[3][1] == '1:1'
    assert 'BODY.PEEK[HEADER.FIELDS ' in provider.commands[3][2]
    assert '<0.4096>' in provider.commands[3][2]
    assert provider.commands[5] == ('UID', 'FETCH', '900', '(UID BODY.PEEK[]<0.65536>)')


def test_old_uidvalidity_or_other_account_cannot_open_same_uid(provider, monkeypatch):
    with imap.connect(imap.configured_account()) as mailbox:
        header, = mailbox.recent()
        provider.validity = b'43'
        with pytest.raises(imap.MailError):
            mailbox.message(header.reference)
    provider.validity = b'42'
    monkeypatch.setenv('BOTHEART_MAIL163_USERNAME', f'other@{163}.com')
    with imap.connect(imap.configured_account()) as mailbox:
        with pytest.raises(imap.MailError):
            mailbox.message(header.reference)
    assert not any(c[0] == 'UID' for c in provider.commands)


def make_context(db=None):
    replies = []
    channel = ChatChannel(platform=Platform.QQ, channel_type=ChannelType.PRIVATE, channel_id='12345')

    async def is_owner(msg):
        return msg.sender_id == '12345'

    async def reply(msg, text, *, record_history=True):
        replies.append((text, record_history))

    ctx = SimpleNamespace(db=db, scheduler=SchedulerService(db, None) if db else None,
                          is_owner=is_owner, send_permission=None, reply=reply)

    async def say(args, *, channel=channel, sender='12345', **updates):
        msg = ChatMessage(platform=channel.platform, channel=channel, sender_id=sender,
                          sender_name='本人', raw_text='/邮箱 ' + args, **updates)
        ctx.msg = msg
        await mail163.command(ctx, msg, args)
        return replies[-1][0] if replies else ''

    return ctx, say, channel, replies


async def test_mail_command_checks_configured_private_owner_and_keeps_replies_out_of_history(provider, monkeypatch):
    _, say, channel, replies = make_context()
    for invalid in (
        {'channel': channel.model_copy(update={'channel_type': ChannelType.GROUP})},
        {'channel': channel.model_copy(update={'platform': Platform.CONSOLE})},
        {'channel': channel.model_copy(update={'channel_id': '67890'})},
        {'sender': '67890'},
        {'is_self': True},
        {'trigger': 'poke'},
    ):
        await say('最近', **invalid)
    assert provider.commands == []
    assert replies == []
    assert mail163.plugin.tools == []
    assert 'Please reply' in await say('最近')
    assert replies[-1][1] is False
    monkeypatch.setenv('BOTHEART_MAIL163_OWNER_CHANNEL', 'qq:private:67890')
    await say('最近')
    assert len(replies) == 1


async def test_search_reads_one_explicit_historical_page(provider):
    _, say, _, _ = make_context()
    for sequence in range(2, 82):
        provider.headers.extend(mail_header(sequence, 900 + sequence, b'Subject: Newsletter\r\n\r\n'))
    assert '没有符合条件' in await say('搜索 收件箱 please reply')
    assert 'Please reply' in await say('搜索 收件箱 第2页 please reply')
    assert [c[1] for c in provider.commands if c[0] == 'FETCH'] == ['2:81', '1:1']


async def test_rules_are_label_previews_and_do_not_open_bodies(provider):
    _, say, _, _ = make_context()
    assert '建议检查' in await say('待处理')
    assert '没有符合条件' in await say('待处理 没有命中')
    assert '预览为「待处理」' in await say('分类预览')
    assert {c[0] for c in provider.commands} == {'LOGIN', 'ID', 'EXAMINE', 'FETCH', 'LOGOUT'}


async def test_mail_deadline_requires_confirmation_before_agenda_write(tmp_path, provider):
    db = DB(tmp_path / 'mail-deadline.db')
    await db.init()
    try:
        _, say, channel, _ = make_context(db)
        starts = (datetime.now(timezone(timedelta(hours=8))) + timedelta(days=2)).replace(microsecond=0)
        with imap.connect(imap.configured_account()) as mailbox:
            header, = mailbox.recent()
        result = await say(f'截止 {header.reference} {starts.isoformat()} | 提交项目表')
        token = result.splitlines()[-1].split()[-1]
        assert (await read_personal_agenda(db, channel.key()))['events'] == {}
        await say(f'确认截止 {token}', sender='456')
        assert (await read_personal_agenda(db, channel.key()))['events'] == {}
        assert '已登记' in await say(f'确认截止 {token}')
        await say(f'确认截止 {token}')
        events = (await read_personal_agenda(db, channel.key()))['events']
        assert len(events) == 1
        event, = events.values()
        assert event['title'] == '提交项目表'
        assert event['starts_at'] == starts.isoformat()
        assert event['deadline'] is True
    finally:
        await db.close()


async def test_followup_uses_thread_references_and_draft_keeps_to_owner_words(tmp_path, provider):
    db = DB(tmp_path / 'mail-follow-up.db')
    await db.init()
    try:
        _, say, _, replies = make_context(db)
        with imap.connect(imap.configured_account()) as mailbox:
            header, = mailbox.recent()
        assert '已跟进' in await say(f'等回复 {header.reference}')
        assert '尚未发现' in await say('跟进状态')
        provider.headers.extend(mail_header(2, 901, b'From: Outsider <x@example.org>\r\nSubject: Please reply\r\n'
                                            b'In-Reply-To: <unrelated@example.org>\r\n\r\n'))
        provider.headers.extend(mail_header(3, 902, b'From: Colleague <colleague@example.org>\r\nSubject: New subject\r\n'
                                            b'References: <root@example.org>\r\n\r\n'))
        status = await say('跟进状态')
        assert '同一线程' in status and '-902' in status and '-901' not in status
        draft = await say(f'草稿 {header.reference} | 已收到；周五提供材料')
        assert '已收到' in draft and '周五提供材料' in draft
        assert 'Please reply' not in draft
        assert all(record_history is False for _, record_history in replies)
        assert '已取消' in await say(f'取消跟进 {header.reference}')
        assert '暂无' in await say('跟进状态')
    finally:
        await db.close()


@pytest.mark.parametrize('outcome', ['send', 'reply', 'unknown', 'revoked', 'cancelled'])
async def test_automatic_reminder_rechecks_threads_and_respects_delivery_guard(tmp_path, provider, outcome):
    db = DB(tmp_path / 'mail-reminder.db')
    await db.init()
    try:
        ctx, say, channel, _ = make_context(db)
        channel_key = channel.key()
        await db.kv_set(channel_key, '0')
        calls = []

        class Adapter:
            async def send(self, target, segments):
                calls.append((target, segments[0].data['text']))
                return SimpleNamespace(segments=segments, group_msg_id='ack')

        ctx.scheduler.adapters = SimpleNamespace(get=lambda platform: Adapter())
        ctx.scheduler.source_permissions[mail163._ORIGIN] = lambda key: mail163._may_deliver(ctx, key)
        account = imap.configured_account()
        with imap.connect(account) as mailbox:
            header, = mailbox.recent()
        code = str(header.reference)
        assert '已跟进' in await say(f'等回复 {code} 1')
        key = mail163._state_key(account, channel_key)
        state = json.loads(await db.kv_get(key))
        state['tracking'][code]['since'] = time.time() - 86460
        await db.kv_set(key, json.dumps(state))
        await mail163._refresh_followups(ctx)
        scheduled, = await ctx.scheduler.list_active(channel_key)

        if outcome == 'reply':
            provider.headers.extend(mail_header(2, 901, b'From: Friend <friend@example.org>\r\n'
                                                b'In-Reply-To: <root@example.org>\r\n\r\n'))
        if outcome == 'unknown':
            provider.available = False
        if outcome == 'revoked':
            async def former_owner(msg):
                return False

            ctx.is_owner = former_owner
        if outcome == 'cancelled':
            assert '已取消' in await say(f'取消跟进 {code}')

        await db.execute('UPDATE scheduled_tasks SET run_at=? WHERE id=?', (time.time() - 1, scheduled['id']))
        await ctx.scheduler._fire_due()
        if outcome == 'send':
            assert calls == [(channel, '⏰ 提醒：有邮件回复跟进已到期，请用 /邮箱 跟进状态 查看。')]
            await mail163._refresh_followups(ctx)
            assert await ctx.scheduler.list_active(channel_key) == []
        else:
            assert calls == []
    finally:
        await db.close()
