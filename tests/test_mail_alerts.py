import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from botheart.core.db import DB
from botheart.identity.companion import CompanionDevices
from botheart.mail163 import Account
from botheart import mail_alerts
from botheart.web.companion import companion_router


class Mail:
    def __init__(self):
        self.folders = {
            'INBOX': (1, {7: 'read', 8: 'unread', 9: 'unread'}),
            mail_alerts.SERVICE_FOLDER: (2, {4: 'unread'}),
        }

    def select(self, folder, *, readonly):
        assert readonly is True
        self.validity, self.rows = self.folders[folder.strip('"')]
        return 'OK', [str(len(self.rows)).encode()]

    def response(self, name):
        assert name == 'UIDVALIDITY'
        return name, [str(self.validity).encode()]

    def uid(self, command, charset, *criteria):
        assert command == 'SEARCH' and charset is None
        if criteria == ('ALL',):
            ids = self.rows
        else:
            match, bounds, unread, undeleted = criteria
            assert (match, unread, undeleted) == ('UID', 'UNSEEN', 'UNDELETED')
            start, stop = map(int, bounds.split(':'))
            ids = [uid for uid, state in self.rows.items() if start <= uid <= stop and state == 'unread']
        return 'OK', [' '.join(map(str, ids)).encode()]


def test_only_new_unread_after_classification(tmp_path, monkeypatch):
    mail = Mail()
    checkpoint = tmp_path / 'mail163-folder-rules' / 'checkpoint.json'
    checkpoint.parent.mkdir()

    def sorted_through(uid, validity=1):
        checkpoint.write_text(json.dumps({'uid': uid, 'validity': validity}))

    @contextmanager
    def connect(account):
        yield SimpleNamespace(_connection=mail)

    monkeypatch.setattr(mail_alerts, 'connect', connect)
    monkeypatch.setattr(mail_alerts, 'configured_account', lambda: Account('owner@163.com', 'code', 'sent'))
    sorted_through(8)
    poll = lambda cursor=None: mail_alerts.poll(tmp_path, cursor, 'device')
    initial = poll()
    assert initial['new_mail'] is False
    inbox = mail.folders['INBOX'][1]
    inbox.update({10: 'unread', 11: 'unread', 12: 'read', 13: 'deleted'})
    assert poll(initial['cursor']) == initial
    del inbox[10]  # Existing sorter moved a low-priority subscription away.
    sorted_through(13)
    alert = poll(initial['cursor'])
    assert alert['new_mail'] is True
    assert poll(alert['cursor']) == {**alert, 'new_mail': False}
    sorted_through(15)
    inbox[14] = 'deleted'
    inbox[15] = 'read'
    assert poll(alert['cursor'])['new_mail'] is False
    mail.folders[mail_alerts.SERVICE_FOLDER][1][5] = 'unread'
    assert poll(alert['cursor'])['new_mail'] is True
    mail.folders['INBOX'] = (3, {20: 'unread'})
    sorted_through(20, validity=3)
    reset = poll(alert['cursor'])
    assert reset['new_mail'] is True  # Only the service folder is new.
    assert poll(reset['cursor'])['new_mail'] is False
    assert mail_alerts.poll(tmp_path, alert['cursor'], 'other-device')['new_mail'] is False


async def test_alerts_are_private_to_the_configured_mail_owner(tmp_path, monkeypatch):
    db = DB(tmp_path / 'test.db')
    await db.init()
    try:
        await db.execute("INSERT INTO persons(id,name) VALUES('owner','owner'),('other','other')")
        await db.execute("INSERT INTO bindings(platform,external_id,person_id,is_owner) VALUES('qq','11','owner',1),('qqbot','22','other',1)")
        devices = CompanionDevices(db)
        tokens = [await devices.redeem(await devices.issue(platform, sender)) for platform, sender in [('qq', '11'), ('qqbot', '22')]]
        monkeypatch.setenv('BOTHEART_MAIL163_OWNER_CHANNEL', 'qq:private:11')
        polls = []

        def poll(path, cursor, device):
            polls.append(cursor)
            return {'new_mail': False, 'cursor': 'opaque'}

        monkeypatch.setattr(mail_alerts, 'poll', poll)
        app = FastAPI()
        app.include_router(companion_router(db, SimpleNamespace()))
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://example.invalid') as client:
            url = '/companion/v1/mail-alerts'
            owner, other = ({'Authorization': 'Bearer ' + token} for token in tokens)
            assert (await client.get(url)).status_code == 401
            assert (await client.get(url, headers=other)).status_code == 403
            result = await client.get(url, headers=owner)
            assert result.json() == {'new_mail': False, 'cursor': 'opaque'}
            assert result.headers['Cache-Control'] == 'no-store'
            await db.execute("UPDATE bindings SET is_owner=0 WHERE external_id='11'")
            assert (await client.get(url, headers=owner)).status_code in (401, 403)
            assert polls == [None]
    finally:
        await db.close()
