"""Mobile mail signals. This path issues only read-only folder and UID commands."""
import hmac
import json
import re
from pathlib import Path

from botheart.mail163 import MailError, configured_account, connect

SERVICE_FOLDER = '&YoBnL2cNUqFSqGAB-'  # 技术服务动态, IMAP modified UTF-7
_CURSOR = re.compile(r'([0-9a-f]{16}):(\d{1,10}):(\d{1,10}):(\d{1,10}):(\d{1,10})\.([0-9a-f]{64})')
_MAX_UID = 2**32 - 1


def _signature(value, device_token):
    if not device_token:
        raise MailError('缺少设备访问令牌。')
    return hmac.digest(device_token.encode(), value.encode(), 'sha256').hex()


def _positions(cursor, scope, token):
    match = _CURSOR.fullmatch(cursor or '')
    if match and match[1] == scope and hmac.compare_digest(match[6], _signature(cursor.rsplit('.', 1)[0], token)):
        return (int(match[2]), int(match[3])), (int(match[4]), int(match[5]))
    return (0, 0), (0, 0)


def _checkpoint(data_dir):
    path = Path(data_dir) / 'mail163-folder-rules' / 'checkpoint.json'
    try:
        with path.open('rb') as source:
            state = json.loads(source.read(256))
        validity, uid = state['validity'], state['uid']
        if type(validity) is int and type(uid) is int and 0 < validity <= _MAX_UID and 0 <= uid <= _MAX_UID:
            return validity, uid
    except (OSError, ValueError, TypeError, KeyError):
        pass
    raise MailError('邮件归类进度不可用。')


def _search(connection, *criteria):
    status, data = connection.uid('SEARCH', None, *criteria)
    if status != 'OK' or not data or not isinstance(data[0], bytes):
        raise MailError('无法只读查询邮件状态。')
    try:
        return [int(tok) for tok in data[0].split()]
    except ValueError:
        raise MailError('邮箱返回了无效的邮件编号。') from None


def _folder(connection, name, previous, checkpoint=None):
    status, _ = connection.select(f'"{name}"', readonly=True)
    if status != 'OK':
        raise MailError('无法只读打开提醒文件夹。')
    _, data = connection.response('UIDVALIDITY')
    if not data or not re.fullmatch(rb'[1-9][0-9]{0,9}', data[-1] or b''):
        raise MailError('邮件编号版本不可用。')
    validity = int(data[-1])
    if checkpoint is not None and checkpoint[0] != validity:
        raise MailError('邮件归类进度已失效。')
    ceiling = checkpoint[1] if checkpoint is not None else max(_search(connection, 'ALL'), default=0)
    old_validity, last = previous
    if old_validity != validity:
        newest = max(_search(connection, 'ALL'), default=0) if checkpoint is not None else ceiling
        return (validity, max(newest, ceiling)), False
    if ceiling <= last:
        return previous, False
    unread = any(_search(connection, 'UID', f'{last + 1}:{ceiling}', 'UNSEEN', 'UNDELETED'))
    return (validity, ceiling), unread


def poll(data_dir, cursor, device_token):
    checkpoint = _checkpoint(data_dir)
    account = configured_account()
    scope = account.scope('i')
    inbox, service = _positions(cursor, scope, device_token)
    with connect(account) as mailbox:
        connection = mailbox._connection
        inbox, inbox_new = _folder(connection, 'INBOX', inbox, checkpoint)
        service, service_new = _folder(connection, SERVICE_FOLDER, service)
    value = f'{scope}:{inbox[0]}:{inbox[1]}:{service[0]}:{service[1]}'
    return {'cursor': f'{value}.{_signature(value, device_token)}', 'new_mail': inbox_new or service_new}
