"""A small read-only IMAP client for one personal 163 mailbox."""
from __future__ import annotations

import imaplib
import os
import re
import ssl
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from hashlib import sha256
from pathlib import Path

RECENT_WINDOW = 80
_HEADER_BYTES = 4096
_MESSAGE_BYTES = 65536
_HEADER_PEEK = (
    '(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES)]'
    f'<0.{_HEADER_BYTES}>)'
)
_MESSAGE_PEEK = f'(UID BODY.PEEK[]<0.{_MESSAGE_BYTES}>)'
_ACCOUNT = re.compile(r'[A-Za-z0-9._+-]{1,100}@163\.com', re.ASCII | re.IGNORECASE)
_FOLDER = re.compile(r'[A-Za-z0-9&+,./_ -]{1,100}', re.ASCII)
_REF = re.compile(r'([is])-([0-9a-f]{16})-([1-9][0-9]{0,9})-([1-9][0-9]{0,9})')
_UID = re.compile(rb'(?:^|[ (])UID ([1-9][0-9]{0,9})(?=[ )]|$)')
_MESSAGE_ID = re.compile(r'<[^<>\s]{1,254}@[^<>\s]{1,254}>')


class MailError(Exception):
    """An error whose message is safe to present to the verified owner."""


@dataclass(frozen=True)
class Account:
    username: str
    password: str = field(repr=False)
    sent_folder: str

    def folder(self, kind: str) -> str:
        return 'INBOX' if kind == 'i' else self.sent_folder

    def scope(self, kind: str) -> str:
        return sha256(f'{self.username}\0{self.folder(kind)}'.encode()).hexdigest()[:16]


def configured_account() -> Account:
    username = os.getenv('BOTHEART_MAIL163_USERNAME', '').strip()
    password = os.getenv('BOTHEART_MAIL163_AUTH_CODE', '')
    password_file = os.getenv('BOTHEART_MAIL163_AUTH_CODE_FILE', '').strip()
    sent_folder = os.getenv('BOTHEART_MAIL163_SENT_FOLDER', '&XfJT0ZAB-').strip()
    if not _ACCOUNT.fullmatch(username) or not _FOLDER.fullmatch(sent_folder):
        raise MailError('请先在 BotHeart 服务进程中配置 163 邮箱。')
    if bool(password) == bool(password_file):
        raise MailError('请在授权码环境变量和授权码文件中任选一种配置。')
    if password_file:
        import stat as _stat
        try:
            p = Path(password_file)
            if p.is_symlink():
                raise MailError('邮箱授权码文件禁止为符号链接，请检查服务配置。')
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
            fd = os.open(str(p), flags)
            fd_owned = True
            try:
                st = os.fstat(fd)
                if not _stat.S_ISREG(st.st_mode):
                    raise MailError('邮箱授权码文件必须是普通文件。')
                if os.name != 'nt' and (st.st_mode & 0o077):
                    raise MailError('邮箱授权码文件权限过宽（需为 0600）。')
                fd_owned = False
                with os.fdopen(fd, 'rb') as file:
                    password = file.read(1027).decode('ascii').removesuffix('\n').removesuffix('\r')
            except BaseException:
                if fd_owned:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                raise
        except MailError:
            raise
        except (OSError, UnicodeError, ValueError):
            raise MailError('无法读取邮箱授权码文件，请检查服务配置。') from None
    if not re.fullmatch(r'[!-~]{1,1024}', password):
        raise MailError('邮箱授权码格式无效，请检查服务配置。')
    return Account(username.lower(), password, sent_folder)


@dataclass(frozen=True)
class Reference:
    kind: str
    scope: str
    validity: int
    uid: int

    def __str__(self) -> str:
        return f'{self.kind}-{self.scope}-{self.validity}-{self.uid}'

    @classmethod
    def parse(cls, text: str) -> Reference:
        match = _REF.fullmatch(text)
        if not match:
            raise MailError('请使用「最近」或「搜索」返回的完整邮件编号。')
        kind, scope, validity, uid = match.groups()
        return cls(kind, scope, int(validity), int(uid))


def _message_ids(value: str) -> list[str]:
    return _MESSAGE_ID.findall(value)


def message_id_digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class Message:
    reference: Reference
    sender: str
    addresses: tuple[str, ...]
    subject: str
    date: str
    message_id: str
    thread_ids: tuple[str, ...]
    body: str = ''
    partial: bool = False


@dataclass(frozen=True)
class Snapshot:
    validity: int
    count: int
    messages: list[Message]

    @property
    def complete(self) -> bool:
        return len(self.messages) == min(self.count, RECENT_WINDOW) and not any(msg.partial for msg in self.messages)


def _parse(reference: Reference, literal: bytes, include_body: bool) -> Message:
    message: EmailMessage = BytesParser(policy=policy.default).parsebytes(literal, headersonly=not include_body)
    sender = message.get('From')
    ids = _message_ids(str(message.get('Message-ID', '')))
    thread_ids = tuple(
        identifier for field_name in ('In-Reply-To', 'References') for value in message.get_all(field_name, ())
        for identifier in _message_ids(str(value))
    )
    body = ''
    partial = len(literal) >= _HEADER_BYTES
    if include_body:
        part = message.get_body(preferencelist=('plain',))
        if part is not None:
            try:
                body = part.get_content(errors='replace').strip()
            except LookupError:
                body = (part.get_payload(decode=True) or b'').decode('utf-8', errors='replace').strip()
        partial = len(literal) >= _MESSAGE_BYTES or len(body) > 1600
    return Message(reference, str(sender or ''), tuple(a.addr_spec.casefold() for a in getattr(sender, 'addresses', ())),
                   str(message.get('Subject', '')), str(message.get('Date', '')),
                   ids[0] if ids else '', thread_ids, body[:1600], partial)


class _IMAP(imaplib.IMAP4_SSL):
    def read(self, size):
        if size > _MESSAGE_BYTES:
            raise self.abort('IMAP literal exceeds read limit')
        return super().read(size)


class Mailbox:
    def __init__(self, connection: imaplib.IMAP4_SSL, account: Account) -> None:
        self._connection = connection
        self._account = account

    def _examine(self, kind: str) -> tuple[int, int]:
        # imaplib maps readonly=True to EXAMINE. Folder names have been restricted to quoted ASCII.
        status, counts = self._connection.select(f'"{self._account.folder(kind)}"', readonly=True)
        if status != 'OK':
            raise MailError('无法只读打开该文件夹，请检查 163 的 IMAP 设置。')
        _, validities = self._connection.response('UIDVALIDITY')
        if not validities or not re.fullmatch(rb'[1-9][0-9]{0,9}', validities[-1] or b''):
            raise MailError('163 没有返回可用于校验邮件编号的 UIDVALIDITY。')
        return int(counts[0] or 0), int(validities[-1])

    def _read(self, result, kind: str, validity: int, *, include_body: bool = False) -> list[Message]:
        status, parts = result
        if status != 'OK':
            raise MailError('163 未完成此次只读查询，请稍后重试。')
        messages = {}
        scope = self._account.scope(kind)
        for index, part in enumerate(parts):
            if not isinstance(part, tuple):
                continue
            metadata, literal = part
            match = _UID.search(metadata)
            if match is None and index + 1 < len(parts) and isinstance(parts[index + 1], bytes):
                match = _UID.search(parts[index + 1])
            if match:
                uid = int(match[1])
                reference = Reference(kind, scope, validity, uid)
                limit = _MESSAGE_BYTES if include_body else _HEADER_BYTES
                messages[uid] = _parse(reference, literal[:limit], include_body)
        return sorted(messages.values(), key=lambda msg: msg.reference.uid, reverse=True)

    def scan(self, kind: str = 'i', page: int = 1) -> Snapshot:
        count, validity = self._examine(kind)
        end = count - (page - 1) * RECENT_WINDOW
        if end <= 0:
            return Snapshot(validity, count, [])
        # Sequence numbers bound each page. Only the UIDs returned with each message become references.
        window = f'{max(1, end - RECENT_WINDOW + 1)}:{end}'
        result = self._connection.fetch(window, _HEADER_PEEK)
        return Snapshot(validity, count, self._read(result, kind, validity))

    def recent(self, kind: str = 'i', page: int = 1) -> list[Message]:
        return self.scan(kind, page).messages

    def message(self, reference: Reference, *, include_body: bool = False) -> Message:
        if reference.scope != self._account.scope(reference.kind):
            raise MailError('这个邮件编号属于另一邮箱或文件夹，请重新查询。')
        _, validity = self._examine(reference.kind)
        if reference.validity != validity:
            raise MailError('该文件夹的邮件编号已重置，请重新查询。')
        query = _MESSAGE_PEEK if include_body else _HEADER_PEEK
        result = self._connection.uid('FETCH', str(reference.uid), query)
        for message in self._read(result, reference.kind, validity, include_body=include_body):
            if message.reference == reference:
                return message
        raise MailError('在当前文件夹中找不到该邮件。')

    def start_tracking(self, reference: Reference) -> tuple[Message, Snapshot]:
        return self.message(reference), self.scan()


@contextmanager
def connect(account: Account):
    connection = _IMAP('imap.' '163.com', 993, ssl_context=ssl.create_default_context(), timeout=10)
    connection.debug = 0
    try:
        status, _ = connection.login(account.username, account.password)
        if status != 'OK':
            raise MailError('163 邮箱授权失败，请检查 IMAP 和客户端授权码。')
        if 'ID' in connection.capabilities:
            status, _ = connection.xatom('ID', '("name" "BotHeart" "version" "1.0")')
            if status != 'OK':
                raise MailError('163 未接受 IMAP 客户端标识。')
        yield Mailbox(connection, account)
    finally:
        try:
            connection.logout()
        except (OSError, imaplib.IMAP4.error):
            with suppress(OSError):
                connection.shutdown()
