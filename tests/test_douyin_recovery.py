import pytest

from botheart.config import settings
from botheart.core.db import DB
from botheart.douyin_recovery import recovery_view
from botheart.identity.companion import CompanionDevices
from botheart.web import companion
from test_companion import companion_client, owner_headers


ROUTE = '/companion/v1/douyin/recovery'


async def test_recovery_status_get_cannot_start_a_challenge(tmp_path, monkeypatch):
    db = DB(tmp_path / 'recovery.db')
    await db.init()
    calls = []

    async def relay(socket, token, op, device):
        calls.append(op)
        return {'state': 'login_required'}

    monkeypatch.setattr(companion, 'request_recovery', relay)
    monkeypatch.setattr(settings, 'douyin_recovery_owner_channel', 'qqbot:private:owner')
    try:
        headers = await owner_headers(db, 'owner')
        async with companion_client(db, None) as client:
            result = await client.get(ROUTE + '?action=start', headers=headers)
            assert result.status_code == 200
            assert result.headers['Cache-Control'] == 'no-store'
            assert result.json() == {'state': 'login_required'}
        assert calls == ['status']
    finally:
        await db.close()


async def test_recovery_denies_other_owner_and_revoked_device(tmp_path, monkeypatch):
    db = DB(tmp_path / 'access.db')
    await db.init()
    monkeypatch.setattr(settings, 'douyin_recovery_owner_channel', 'qqbot:private:owner')

    async def relay(socket, token, op, device):
        await devices.revoke(owner['Authorization'].split()[1])
        return {'state': 'qr', 'image': 'synthetic'}

    monkeypatch.setattr(companion, 'request_recovery', relay)
    try:
        owner = await owner_headers(db, 'owner')
        other = await owner_headers(db, 'other')
        devices = CompanionDevices(db)
        async with companion_client(db, None) as client:
            path = ROUTE + '/start'
            assert (await client.post(path)).status_code == 401
            assert (await client.post(path, headers=other)).status_code == 403
            assert (await client.post(path, headers=owner)).status_code == 401
            assert (await client.post(path, headers=owner)).status_code == 401
    finally:
        await db.close()


@pytest.mark.parametrize('op,expiry', [('status', 101), ('cancel', 101), ('poll', 100), ('start', 221)])
def test_challenge_image_is_not_returned_outside_its_valid_operation_and_lifetime(op, expiry):
    data = {'state': 'qr', 'image': 'iVBORw0KGgoAAAAA', 'expires_at': expiry}
    assert recovery_view(data, op, now=100) != data


def test_recovery_rejects_a_truncated_png_even_with_valid_expiry():
    data = {'state': 'qr', 'image': 'iVBORw0KGgoAAAAA', 'expires_at': 101}
    assert recovery_view(data, 'start', now=100) == {'state': 'unavailable'}
