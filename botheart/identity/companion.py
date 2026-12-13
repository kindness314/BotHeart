"""Phone credentials bound to a proven QQ owner account."""
import hashlib
import re
import secrets
import time
import uuid
from dataclasses import dataclass

from botheart.core.db import DB


from botheart.config import settings


class CompanionDevices:
    def __init__(self, db: DB):
        self.db = db

    _authorized_devices = (
        'SELECT d.id,d.person_id,d.channel_id,d.last_seen_at,d.platform,d.account FROM companion_devices d JOIN bindings b '
        'ON b.platform=d.platform AND b.external_id=d.account AND b.person_id=d.person_id AND b.is_owner=1 '
        "JOIN bindings c ON c.platform='companion' AND c.external_id=d.channel_id AND c.person_id=d.person_id "
    )

    @staticmethod
    def _digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    async def issue(self, platform: str, account: str) -> str:
        if platform not in {'qqbot', 'qq'}:
            raise ValueError('请从本人 QQ 私聊申请配对码。')
        code = 'bhp_' + secrets.token_urlsafe(24)
        async with self.db.transaction():
            binding = await self.db.query_one(
                'SELECT person_id FROM bindings WHERE platform=? AND external_id=? AND is_owner=1', (platform, account))
            if not binding:
                raise ValueError('当前 QQ 未绑定拥有者身份。')
            now = time.time()
            await self.db.execute('DELETE FROM companion_pairings WHERE expires_at<=? OR person_id=?', (now, binding['person_id']))
            await self.db.execute('INSERT INTO companion_pairings(code_hash,person_id,platform,account,expires_at) VALUES(?,?,?,?,?)',
                                  (self._digest(code), binding['person_id'], platform, account, now + 600))
        return code

    async def redeem(self, code: str, *, label: str = '') -> str:
        invalid = '配对码无效、已过期或已使用。'
        if not re.fullmatch(r'bhp_[A-Za-z0-9_-]{32}', code):
            raise ValueError(invalid)
        code_hash = self._digest(code)
        query = (
            'SELECT c.* FROM companion_pairings c JOIN bindings b ON b.platform=c.platform '
            'AND b.external_id=c.account AND b.person_id=c.person_id AND b.is_owner=1 '
            'WHERE c.code_hash=? AND c.expires_at>?'
        )
        if not await self.db.query_one(query, (code_hash, time.time())):
            raise ValueError(invalid)
        token = 'bhd_' + secrets.token_urlsafe(32)
        async with self.db.transaction():
            pairing = await self.db.query_one(query, (code_hash, time.time()))
            if not pairing:
                raise ValueError(invalid)
            person = pairing['person_id']
            binding = await self.db.query_one(
                "SELECT external_id FROM bindings WHERE platform='companion' AND person_id=?", (person,))
            channel = binding['external_id'] if binding else uuid.uuid4().hex
            if not binding:
                await self.db.execute("INSERT INTO bindings(platform,external_id,person_id) VALUES('companion',?,?)", (channel, person))
            now = time.time()
            await self.db.execute(
                'INSERT INTO companion_devices(token_hash,channel_id,person_id,platform,account,id,created_at,last_seen_at,label)'
                ' VALUES(?,?,?,?,?,?,?,?,?)',
                (self._digest(token), channel, person, pairing['platform'], pairing['account'], uuid.uuid4().hex,
                 now, now, label),
            )
            await self.db.execute('DELETE FROM companion_pairings WHERE code_hash=?', (pairing['code_hash'],))
        return token

    async def authenticate(self, token: str) -> dict | None:
        if not re.fullmatch(r'bhd_[A-Za-z0-9_-]{43}', token):
            return None
        digest = self._digest(token)
        now = time.time()
        expires_before = now - settings.companion_device_idle_days * 86400
        device = await self.db.query_one(self._authorized_devices + 'WHERE d.token_hash=? AND d.last_seen_at>?',
                                         (digest, expires_before))
        if device is None:
            return None
        last_seen = device.pop('last_seen_at')
        if now - last_seen >= 300:
            await self.db.execute('UPDATE companion_devices SET last_seen_at=max(last_seen_at,?) WHERE token_hash=?',
                                  (now, digest))
        return device

    async def has_authorized_channel(self, channel_id: str) -> bool:
        cutoff = time.time() - settings.companion_device_idle_days * 86400
        return bool(await self.db.query_one(self._authorized_devices + 'WHERE d.channel_id=? AND d.last_seen_at>? LIMIT 1',
                                            (channel_id, cutoff)))

    async def authorized_pairing_for_channel(self, channel_id: str) -> dict | None:
        """返回该伴侣私聊通道当前有效的配对记录（platform/account/person_id），失效或未配对返回 None（#11）。"""
        cutoff = time.time() - settings.companion_device_idle_days * 86400
        return await self.db.query_one(
            self._authorized_devices + 'WHERE d.channel_id=? AND d.last_seen_at>? ORDER BY d.last_seen_at DESC LIMIT 1',
            (channel_id, cutoff),
        )

    async def authorized_pairing_match(
        self, channel_id: str, platform: str, account: str, *, device_id: str = ""
    ) -> dict | None:
        """按通道、原 QQ 绑定及可选发起设备 ID 精确复验伴侣配对，防止多设备共享通道越权替代（P1-03）。"""
        cutoff = time.time() - settings.companion_device_idle_days * 86400
        if device_id:
            return await self.db.query_one(
                self._authorized_devices
                + 'WHERE d.id=? AND d.channel_id=? AND d.platform=? AND d.account=? AND d.last_seen_at>? LIMIT 1',
                (device_id, channel_id, platform, account, cutoff),
            )
        return await self.db.query_one(
            self._authorized_devices
            + 'WHERE d.channel_id=? AND d.platform=? AND d.account=? AND d.last_seen_at>? '
            'ORDER BY d.last_seen_at DESC LIMIT 1',
            (channel_id, platform, account, cutoff),
        )

    async def list_devices(self) -> list[dict]:
        return await self.db.query('SELECT id,platform,account,created_at,last_seen_at,label FROM companion_devices '
                                   'ORDER BY created_at DESC,id')

    async def revoke_device(self, device_id: str) -> bool:
        return bool(await self.db.execute_mod('DELETE FROM companion_devices WHERE id=?', (device_id,)))

    async def revoke(self, token: str) -> None:
        await self.db.execute('DELETE FROM companion_devices WHERE token_hash=?', (self._digest(token),))

    async def revoke_from_qq(self, platform: str, account: str) -> int:
        async with self.db.transaction():
            await self.db.execute('DELETE FROM companion_pairings WHERE platform=? AND account=?', (platform, account))
            return await self.db.execute_mod('DELETE FROM companion_devices WHERE platform=? AND account=?', (platform, account))


class CompanionBusy(BlockingIOError):
    """The turn was rejected before it could save the user message."""


async def prune_companion_receipts(db: DB) -> None:
    # Accepted receipts can still have a turn in progress. Keep both nonterminal states.
    await db.execute("DELETE FROM companion_receipts WHERE status IN ('completed','rejected') AND created_at<?",
                     (time.time() - 30 * 86400,))


@dataclass(frozen=True)
class CompanionReceipt:
    db: DB
    channel_key: str
    request_id: str

    @property
    def key(self) -> tuple[str, str]:
        return self.channel_key, self.request_id

    async def claim(self, text_hash: str) -> bool:
        return bool(await self.db.execute_mod(
            "INSERT INTO companion_receipts(channel_key,request_id,text_hash,status,created_at) VALUES(?,?,?,'pending',?) "
            "ON CONFLICT(channel_key,request_id) DO NOTHING", (*self.key, text_hash, time.time()),
        ))

    async def read(self) -> dict | None:
        return await self.db.query_one(
            'SELECT text_hash,status FROM companion_receipts WHERE channel_key=? AND request_id=?', self.key,
        )

    async def was_saved(self) -> bool:
        return bool(await self.db.query_one(
            "SELECT 1 FROM messages WHERE channel_key=? AND platform_msg_id=? AND role='user' "
            "UNION ALL SELECT 1 FROM message_trash WHERE channel_key=? AND platform_msg_id=? AND role='user' LIMIT 1",
            (*self.key, *self.key),
        ))

    async def record(self, status: str) -> None:
        await self.db.execute(
            'UPDATE companion_receipts SET status=? WHERE channel_key=? AND request_id=?', (status, *self.key),
        )

    def payload(self, status: str) -> dict:
        return {'receipt': {'request_id': self.request_id, 'status': status}}
