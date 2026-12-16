"""Owner-private, deterministic access to 163 mail and local follow-ups."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
import unicodedata
from datetime import datetime
from uuid import uuid4

from botheart.core.clock import from_ts
from botheart.core.outbound_history import record_safe_plugin_event
from botheart.mail163 import (
    RECENT_WINDOW, Account, Mailbox, MailError, Message, Reference, Snapshot,
    configured_account, connect, message_id_digest,
)
from botheart.plugins.base import BotPlugin, PluginContext
from botheart.plugins.builtin.agenda import change_personal_agenda
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform

plugin = BotPlugin('mail163', description='拥有者 QQ 私聊的 163 邮箱只读查询')

_HELP = '''163 邮箱只读查询
/邮箱 最近 [收件箱|已发送] [1–10]
/邮箱 搜索 [收件箱|已发送] [第N页] 关键词
/邮箱 打开 邮件编号
/邮箱 待处理 [关键词]
/邮箱 分类预览
/邮箱 等回复 邮件编号 [天数]
/邮箱 跟进状态
/邮箱 取消跟进 邮件编号
/邮箱 草稿 邮件编号 [通用|正式] | 要点一；要点二
/邮箱 截止 邮件编号 带时区的 ISO 时间 | 事项
/邮箱 确认截止 确认码'''
_DAY = 86400
_PENDING_LIFETIME = _DAY
_MAX_TRACKED = 20
_LIST_LIMIT = 10
_ORIGIN = 'mail163-followup'
_CHECK_INTERVAL = 15 * 60
_ALERT_FRESHNESS = 300
_ALERT_TEXT = '有邮件回复跟进已到期，请用 /邮箱 跟进状态 查看。'
_refresh_task: asyncio.Task | None = None
_ACTION_WORDS = ('请回复', '请确认', '待办', '截止', '请提交', 'please reply', 'action required', 'rsvp', 'deadline')
_OTHER_RULES = (
    ('账单支付', ('账单', '发票', '付款', 'invoice', 'receipt')),
    ('通知', ('通知', '纪要', 'newsletter', 'announcement')),
)
_QQ_MARKDOWN = str.maketrans('<>[]()!@:/._*`#~|\\', '＜＞［］（）！＠：／．＿＊｀＃～｜＼')
_ISO_DEADLINE = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})', re.ASCII)


def _configured_channel() -> str:
    return os.getenv('BOTHEART_MAIL163_OWNER_CHANNEL', '').strip()


async def _owner_in_channel(ctx: PluginContext, msg: ChatMessage) -> bool:
    channel = msg.channel
    return bool(
        msg.platform in (Platform.QQ, Platform.QQBOT) and msg.platform == channel.platform
        and channel.channel_type == ChannelType.PRIVATE and msg.sender_id and msg.sender_id == channel.channel_id
        and channel.key() == _configured_channel() and (ctx.send_permission is None or ctx.send_permission(channel))
        and await ctx.is_owner(msg)
    )


async def _authorized(ctx: PluginContext, msg: ChatMessage) -> bool:
    return bool(ctx is not None and ctx.msg is msg and not msg.is_self and msg.trigger == 'message'
                and await _owner_in_channel(ctx, msg))


def _visible(value: str, *, multiline: bool = False) -> str:
    value = ''.join(c for c in value if c in '\n\t' or unicodedata.category(c) not in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp'))
    return value.strip() if multiline else ' '.join(value.split())


def _mail_text(value: str, platform: Platform, *, multiline: bool = False) -> str:
    visible = _visible(value, multiline=multiline)
    return visible.translate(_QQ_MARKDOWN) if platform == Platform.QQBOT else visible


def _summary(message: Message, platform: Platform) -> str:
    subject = _mail_text(message.subject, platform)[:100] or '（无主题）'
    sender = _mail_text(message.sender, platform)[:75] or '（未知发件人）'
    date = _mail_text(message.date, platform)[:42]
    return f'{message.reference}  {subject}\n  {sender}' + (f'  |  {date}' if date else '')


def _render_list(title: str, messages: list[tuple[Message, str]], platform: Platform, limit: int) -> str:
    if not messages:
        return title + '\n没有符合条件的邮件。'
    lines = [title]
    for message, label in messages[:limit]:
        lines.append(_summary(message, platform) + (f'\n  {label}' if label else ''))
    if len(messages) > limit:
        lines.append(f'共 {len(messages)} 封，显示前 {limit} 封。')
    return '\n'.join(lines)


def _folder_arg(argument: str) -> tuple[str, str]:
    parts = argument.split(maxsplit=1)
    if parts and parts[0] in ('收件箱', '已发送'):
        return ('i' if parts[0] == '收件箱' else 's'), parts[1] if len(parts) == 2 else ''
    return 'i', argument


def _terms(text: str, terms: tuple[str, ...]) -> str:
    return next((term for term in terms if term in text), '')


async def _from_mail(account: Account, operation, *args, **kwargs):
    def read():
        with connect(account) as mailbox:
            return operation(mailbox, *args, **kwargs)

    return await asyncio.to_thread(read)


async def _listing(account: Account, action: str, argument: str, platform: Platform) -> str:
    limit = _LIST_LIMIT
    page = 1
    folder, argument = _folder_arg(argument) if action in ('最近', '搜索') else ('i', argument)
    if action == '搜索' and argument:
        words = argument.split(maxsplit=1)
        page_match = re.fullmatch(r'第([1-9][0-9]{0,5})页', words[0])
        if page_match:
            page, argument = int(page_match[1]), words[1] if len(words) == 2 else ''
    keyword = argument.casefold()
    folder_name = '收件箱' if folder == 'i' else '已发送'
    title = f'{folder_name}第 {page} 页 · 每页最多 {RECENT_WINDOW} 封 · {action}'
    if action == '最近' and argument:
        if not re.fullmatch(r'(?:[1-9]|10)', argument):
            raise MailError('最近邮件条数请填 1 至 10。')
        limit = int(argument)
    if action == '搜索' and not keyword:
        raise MailError('请输入要搜索的发件人或主题关键词。')
    if action == '分类预览' and argument:
        raise MailError('请发送「/邮箱 分类预览」。')
    messages = await _from_mail(account, Mailbox.recent, folder, page)
    rows = []
    for message in messages:
        searchable = f'{_visible(message.sender)}\n{_visible(message.subject)}'.casefold()
        subject = _visible(message.subject).casefold()
        label = ''
        if action == '搜索' and keyword not in searchable:
            continue
        if action == '待处理':
            matched = (keyword if keyword in searchable else '') if keyword else _terms(subject, _ACTION_WORDS)
            if not matched:
                continue
            label = f'建议检查，命中「{_mail_text(matched, platform)[:80]}」'
        if action == '分类预览':
            for category, words in (('待处理', _ACTION_WORDS), *_OTHER_RULES):
                matched = _terms(subject, words)
                if matched:
                    label = f'预览为「{category}」，命中「{matched}」'
                    break
            else:
                label = '预览为「其他」'
        rows.append((message, label))
    return _render_list(title, rows, platform, limit)


def _state_key(account: Account, channel: str) -> str:
    return f'mail163:{channel}:{account.scope("i")}'


async def _read_state(ctx: PluginContext, key: str) -> dict:
    if ctx.db is None:
        raise MailError('本地数据库未就绪。')
    raw = await ctx.db.kv_get(key)
    return json.loads(raw) if raw else {'tracking': {}, 'pending': {}}


async def _save_state(ctx: PluginContext, key: str, state: dict) -> None:
    await ctx.db.kv_set(key, json.dumps(state, ensure_ascii=False))


async def _source_owner(ctx: PluginContext, key: str) -> bool:
    parts = key.split(':', 2)
    if len(parts) != 3 or parts[0] not in ('qq', 'qqbot') or parts[1] != 'private' or not parts[2]:
        return False
    if key != _configured_channel() or await ctx.db.kv_get(key) != '0':
        return False
    platform, _, recipient = parts
    channel = ChatChannel(platform=Platform(platform), channel_type=ChannelType.PRIVATE, channel_id=recipient)
    actor = ChatMessage(platform=channel.platform, channel=channel, sender_id=recipient, sender_name='')
    return await _owner_in_channel(ctx, actor)


async def _may_deliver(ctx: PluginContext, channel: str) -> bool:
    try:
        if not await _source_owner(ctx, channel):
            return False
        account = await asyncio.to_thread(configured_account)
        key = _state_key(account, channel)
        state = await _read_state(ctx, key)
        fresh_until = state.get('alert_until', 0)
        if not state.get('alert') or time.time() >= fresh_until:
            return False
        snapshot = await _from_mail(account, Mailbox.scan)
        if not await _source_owner(ctx, channel):
            return False
        current = await _read_state(ctx, key)
        now = time.time()
        if now >= fresh_until or fresh_until != current.get('alert_until'):
            return False
        for code in current.get('alert', ()):
            entry = current['tracking'].get(code)
            if entry is not None and _assess(code, entry, snapshot, account, now)[1]:
                return True
        return False
    except Exception:
        return False


def _due(entry: dict, now: float) -> bool:
    return now >= entry['since'] + entry['days'] * _DAY


def _assess(code: str, entry: dict, snapshot: Snapshot | None, account: Account, now: float) -> tuple[str, bool]:
    if entry.get('reply'):
        return f"已发现同一线程邮件 {entry['reply']}", False
    if snapshot is None:
        return '暂时无法只读检查，未判定回复状态。', False
    reference = Reference.parse(code)
    if entry['inbox_validity'] != snapshot.validity:
        return '收件箱编号已重置，请用有效邮件编号重新登记。', False
    if reference.scope != account.scope(reference.kind):
        return '跟进的文件夹已改变，请重新登记。', False
    for message in snapshot.messages:
        if (reference.kind == 'i' and message.reference.uid <= reference.uid
                or not message.addresses or account.username in message.addresses):
            continue
        if any(message_id_digest(identifier) == entry['thread'] for identifier in message.thread_ids):
            entry['reply'] = str(message.reference)
            return f"已发现同一线程邮件 {entry['reply']}", False
    if not snapshot.complete:
        return '本次未能完整取得范围内的邮件头，未判定回复状态。', False
    if snapshot.count > RECENT_WINDOW and snapshot.messages and snapshot.messages[-1].reference.uid > entry['checked_through']:
        return '两次检查之间有邮件超出扫描范围，请重新登记以继续跟进。', False
    if snapshot.messages:
        entry['checked_through'] = max(entry['checked_through'], snapshot.messages[0].reference.uid)
    due = _due(entry, now)
    status = '已到跟进时间，建议查看' if due else '仍在等待'
    return f'{status}，本次范围内尚未发现回复。', due


async def _set_alert(ctx: PluginContext, channel: str, state: dict, due: list[str], now: float) -> None:
    state['alert'] = []
    state['alert_until'] = 0
    events = {}
    day = from_ts(now).date().isoformat()
    if due and state.get('alert_day') != day:
        state['alert'] = due
        state['alert_day'] = day
        state['alert_until'] = now + _ALERT_FRESHNESS
        events[day] = (now + 2, _ALERT_TEXT)
    await ctx.scheduler.replace_source(channel, _ORIGIN, events, now + _ALERT_FRESHNESS, now=now)


async def _check_followups(ctx: PluginContext, channel: str, account: Account, *,
                           msg: ChatMessage | None = None) -> list[str]:
    key = _state_key(account, channel)
    previous = (await _read_state(ctx, key))['tracking']
    if not previous:
        return []
    snapshot = None
    if any(not entry.get('reply') for entry in previous.values()):
        try:
            snapshot = await _from_mail(account, Mailbox.scan)
        except Exception:
            # Provider errors can contain private data. Unconfirmed scans cannot authorize delivery.
            pass
    async with ctx.db.transaction():
        allowed = await (_authorized(ctx, msg) if msg is not None else _source_owner(ctx, channel))
        if not allowed:
            return []
        state = await _read_state(ctx, key)
        lines, due = [], []
        now = time.time()
        for code, entry in state['tracking'].items():
            if entry != previous.get(code):
                continue
            status, should_alert = _assess(code, entry, snapshot, account, now)
            lines.append(f'{code}  {status}')
            if should_alert:
                due.append(code)
        if msg is None:
            await _set_alert(ctx, channel, state, due, now)
        elif state.get('alert') and not any(code in due for code in state['alert']):
            await _set_alert(ctx, channel, state, [], now)
        await _save_state(ctx, key, state)
    return lines


async def _refresh_followups(ctx: PluginContext) -> None:
    channel = _configured_channel()
    if await _source_owner(ctx, channel):
        account = await asyncio.to_thread(configured_account)
        await _check_followups(ctx, channel, account)


async def _refresh_loop(ctx: PluginContext) -> None:
    while True:
        try:
            await _refresh_followups(ctx)
        except Exception:
            # Keep transient failures and identity/configuration changes out of logs.
            pass
        await asyncio.sleep(_CHECK_INTERVAL)


@plugin.setup
async def _setup(ctx: PluginContext) -> None:
    global _refresh_task
    if _refresh_task is not None and not _refresh_task.done():
        _refresh_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _refresh_task
        _refresh_task = None
    if ctx.scheduler is None or ctx.db is None or not _configured_channel():
        return
    ctx.scheduler.source_permissions[_ORIGIN] = lambda channel: _may_deliver(ctx, channel)
    _refresh_task = asyncio.create_task(_refresh_loop(ctx))


@plugin.teardown
async def _teardown(ctx: PluginContext) -> None:
    global _refresh_task
    if ctx.scheduler is not None:
        ctx.scheduler.source_permissions.pop(_ORIGIN, None)
    if _refresh_task is not None:
        task, _refresh_task = _refresh_task, None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _follow(ctx: PluginContext, msg: ChatMessage, account: Account, action: str, argument: str) -> str:
    if ctx.db is None or ctx.scheduler is None:
        raise MailError('邮箱跟进提醒尚未就绪。')
    channel = msg.channel.key()
    key = _state_key(account, channel)
    if action == '跟进状态':
        if argument:
            raise MailError('请发送「/邮箱 跟进状态」。')
        lines = await _check_followups(ctx, channel, account, msg=msg)
        if not lines:
            return '暂无等待回复的邮件。'
        return '\n'.join([f'回复跟进 · 检查收件箱最近 {RECENT_WINDOW} 封', *lines])

    parts = argument.split()
    if not parts or len(parts) > (2 if action == '等回复' else 1):
        raise MailError('请提供完整邮件编号。等回复命令还可指定等待天数。')
    reference = Reference.parse(parts[0])
    code = str(reference)
    days = 3
    if len(parts) == 2:
        if not re.fullmatch(r'[1-9][0-9]?', parts[1]) or int(parts[1]) > 30:
            raise MailError('请填写 1 至 30 天。')
        days = int(parts[1])
    if action == '等回复':
        message, snapshot = await _from_mail(account, Mailbox.start_tracking, reference)
        if not message.message_id or message.partial:
            raise MailError('邮件没有可用的完整 Message-ID，无法按线程跟进。')
        if not snapshot.complete or (reference.kind == 'i' and reference.validity != snapshot.validity):
            raise MailError('暂时无法建立完整的收件箱检查记录，请稍后重试。')
    async with ctx.db.transaction():
        if not await _authorized(ctx, msg):
            return ''
        state = await _read_state(ctx, key)
        tracking = state['tracking']
        if action == '取消跟进':
            if tracking.pop(code, None) is None:
                raise MailError('找不到这封邮件的跟进记录。')
            response = f'已取消跟进 {code}。'
        else:
            existing = tracking.get(code)
            if existing is None and len(tracking) >= _MAX_TRACKED:
                raise MailError('跟进记录已满，请先取消一条。')
            now = time.time()
            entry = {'thread': message_id_digest(message.message_id), 'since': now, 'days': days,
                     'inbox_validity': snapshot.validity,
                     'checked_through': snapshot.messages[0].reference.uid if snapshot.messages else 0}
            _assess(code, entry, snapshot, account, now)
            tracking[code] = entry
            response = f'已跟进 {code}。如 {days} 天后仍未发现回复，将在当前 QQ 私聊提醒。'
            if entry.get('reply'):
                response = f"已跟进 {code}，已发现同一线程邮件 {entry['reply']}。"
        if state.get('alert') and code in state['alert']:
            await _set_alert(ctx, channel, state, [], time.time())
        await _save_state(ctx, key, state)
    return response


async def _draft(account: Account, argument: str, platform: Platform) -> str:
    left, separator, points = argument.partition('|')
    parts = left.split()
    if not separator or len(parts) not in (1, 2) or (len(parts) == 2 and parts[1] not in ('通用', '正式')):
        raise MailError('请发送「/邮箱 草稿 邮件编号 [通用|正式] | 要点一；要点二」。')
    details = [point for raw in re.split(r'[;；\n]+', points) if (point := _mail_text(raw, platform))]
    if not details or len(details) > 8 or sum(map(len, details)) > 800:
        raise MailError('请填写 1 至 8 条要点，总长度至多 800 字。')
    await _from_mail(account, Mailbox.message, Reference.parse(parts[0]))
    formal = len(parts) == 2 and parts[1] == '正式'
    greeting, closing = ('您好，', '此致\n敬礼') if formal else ('你好，', '谢谢！')
    return '\n'.join(['回复草稿（仅预览）', greeting, '', *(f'{index}. {point}' for index, point in enumerate(details, 1)),
                      '', closing])


async def _deadline(ctx: PluginContext, msg: ChatMessage, account: Account, action: str, argument: str) -> str:
    if ctx.db is None or ctx.scheduler is None:
        raise MailError('个人日程尚未就绪。')
    key = _state_key(account, msg.channel.key())
    if action == '截止':
        left, separator, title = argument.partition('|')
        parts = left.split()
        title = _visible(title)
        if not separator or len(parts) != 2 or not 1 <= len(title) <= 100 or not _ISO_DEADLINE.fullmatch(parts[1]):
            raise MailError('请提供邮件编号、带时区的 ISO 时间和事项，例如 2027-01-10T15:00+08:00 | 提交材料。')
        reference = Reference.parse(parts[0])
        try:
            start = datetime.fromisoformat(parts[1])
        except ValueError:
            raise MailError('日期或时区无效。') from None
        if start.timestamp() <= time.time():
            raise MailError('截止时间须在未来。')
        await _from_mail(account, Mailbox.message, reference)
    elif not re.fullmatch(r'[0-9a-f]{12}', argument):
        raise MailError('请使用「截止」返回的确认码。')
    async with ctx.db.transaction():
        if not await _authorized(ctx, msg):
            return ''
        state = await _read_state(ctx, key)
        now = time.time()
        pending = {code: item for code, item in state['pending'].items() if item['expires'] > now}
        if action == '截止':
            if len(pending) >= _MAX_TRACKED:
                raise MailError('待确认事项已满，请先确认一条或等待过期。')
            code = uuid4().hex[:12]
            pending[code] = {'title': title, 'start': start.isoformat(), 'expires': now + _PENDING_LIFETIME}
            shown = _mail_text(title, msg.platform)
            response = f'待确认邮件截止事项 {reference}\n{shown}  {start.isoformat()}\n/邮箱 确认截止 {code}'
        else:
            item = pending.pop(argument, None)
            if item is None:
                raise MailError('没有可用的确认码，或它已确认、已过期。')
            if datetime.fromisoformat(item['start']).timestamp() <= now:
                raise MailError('截止时间已过，请重新登记。')
            event = await change_personal_agenda(ctx.db, ctx.scheduler, msg.channel.key(), 'add', argument,
                                                 item['title'], item['start'], None, deadline=True)
            response = f"已登记个人日程「{_mail_text(event['title'], msg.platform)}」{event['starts_at']}。"
        state['pending'] = pending
        await _save_state(ctx, key, state)
    return response


async def _run(ctx: PluginContext, msg: ChatMessage, args: str) -> str:
    parts = args.split(maxsplit=1)
    if not parts or parts == ['帮助']:
        return _HELP
    action = parts[0]
    argument = parts[1].strip() if len(parts) == 2 else ''
    account = await asyncio.to_thread(configured_account)
    if action in ('最近', '搜索', '待处理', '分类预览'):
        return await _listing(account, action, argument, msg.platform)
    if action == '打开':
        message = await _from_mail(account, Mailbox.message, Reference.parse(argument), include_body=True)
        body = _mail_text(message.body, msg.platform, multiline=True)
        excerpt = '\n'.join(f'  {line}' for line in body.splitlines()) if body else '  （没有可显示的纯文本）'
        suffix = '\n  （预览已截断）' if message.partial else ''
        return f'邮件内容预览\n{_summary(message, msg.platform)}\n\n{excerpt}{suffix}'
    if action in ('等回复', '跟进状态', '取消跟进'):
        return await _follow(ctx, msg, account, action, argument)
    if action == '草稿':
        return await _draft(account, argument, msg.platform)
    if action in ('截止', '确认截止'):
        return await _deadline(ctx, msg, account, action, argument)
    return _HELP


_SAFE_ACTION_LABELS = {
    '最近': '查看最近邮件列表',
    '搜索': '搜索邮件',
    '待处理': '查看待处理邮件',
    '分类预览': '查看邮件分类预览',
    '打开': '查看一封邮件详情',
    '等回复': '标记邮件等待回复',
    '跟进状态': '查看邮件跟进状态',
    '取消跟进': '取消邮件跟进',
    '草稿': '整理邮件回复草稿',
    '截止': '从邮件提取截止事项',
    '确认截止': '确认登记邮件截止日程',
    '帮助': '查看邮箱命令帮助',
}


# Apply the complete private-channel check ourselves so rejected uses get no plugin reply.
@plugin.command('邮箱', description='指定 QQ 拥有者私聊的 163 邮箱')
async def command(ctx: PluginContext, msg: ChatMessage, _args: str) -> None:
    command_parts = msg.raw_text.strip().split(maxsplit=1)
    if not command_parts or command_parts[0] != '/邮箱':
        return
    try:
        if not await _authorized(ctx, msg):
            return
        raw_arg = command_parts[1] if len(command_parts) == 2 else ''
        action = raw_arg.split(maxsplit=1)[0] if raw_arg.strip() else '帮助'
        try:
            response = await _run(ctx, msg, raw_arg)
        except MailError as exc:
            response = str(exc)
        except Exception:
            # IMAP, MIME and DB exceptions may include credentials or other private data.
            response = '邮箱操作暂时无法完成，请检查服务配置或稍后重试。'
        if response and await _authorized(ctx, msg):
            await ctx.reply(msg, response, record_history=False)
            action_label = _SAFE_ACTION_LABELS.get(action, '使用邮箱功能')
            await record_safe_plugin_event(
                getattr(ctx, 'db', None),
                msg.channel,
                'mail163',
                f'主人刚通过 /邮箱 执行了「{action_label}」（为保护隐私，邮件内容未保存）',
            )
    except Exception:
        # The known command is consumed even if verification or delivery fails.
        return
