"""通过两个真实私聊账号的持有码证明关联身份，不合并人物或历史记录。"""
from __future__ import annotations

import hashlib
import secrets
import time

from botheart.core.db import DB


class IdentityLinkService:
    TOKEN_TTL_SECONDS = 600

    def __init__(self, db: DB) -> None:
        self.db = db

    async def initialize(self) -> None:
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS identity_link_requests ("
            "token_hash TEXT PRIMARY KEY, person_id TEXT NOT NULL, "
            "channel_key TEXT NOT NULL, expires_at REAL NOT NULL, "
            "UNIQUE(person_id, channel_key))"
        )

    async def _authenticate(self, person_id: str, channel_key: str) -> None:
        parts = channel_key.split(":", 2)
        if len(parts) != 3 or parts[1] != "private" or not parts[2]:
            raise ValueError("身份关联只能在本人私聊中操作。")
        row = await self.db.query_one(
            "SELECT b.person_id FROM bindings b JOIN persons p ON p.id=b.person_id "
            "WHERE b.platform=? AND b.external_id=? AND b.person_id=?",
            (parts[0], parts[2], person_id),
        )
        if not row:
            raise ValueError("当前私聊没有匹配的真实身份绑定。")

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    async def request(self, person_id: str, channel_key: str) -> str:
        token = secrets.token_urlsafe(24)
        async with self.db.transaction():
            await self._authenticate(person_id, channel_key)
            await self.db.execute(
                "DELETE FROM identity_link_requests WHERE expires_at<=? "
                "OR (person_id=? AND channel_key=?)",
                (time.time(), person_id, channel_key),
            )
            await self.db.execute(
                "INSERT INTO identity_link_requests(token_hash,person_id,channel_key,expires_at) "
                "VALUES(?,?,?,?)",
                (self._hash(token), person_id, channel_key, time.time() + self.TOKEN_TTL_SECONDS),
            )
        return token

    async def confirm(self, person_id: str, channel_key: str, token: str) -> dict:
        async with self.db.transaction():
            await self._authenticate(person_id, channel_key)
            row = await self.db.query_one(
                "SELECT * FROM identity_link_requests WHERE token_hash=? AND expires_at>?",
                (self._hash(token), time.time()),
            )
            if not row:
                raise ValueError("关联码无效、已过期或已使用，请重新申请。")
            if row["channel_key"] == channel_key or row["person_id"] == person_id:
                raise ValueError("请在另一个尚未关联的人物身份私聊中确认。")
            await self._authenticate(row["person_id"], row["channel_key"])
            person_a, person_b = sorted((person_id, row["person_id"]))
            created_at = time.time()
            await self.db.execute(
                "INSERT OR IGNORE INTO identity_links(person_a,person_b,created_at) VALUES(?,?,?)",
                (person_a, person_b, created_at),
            )
            await self.db.execute(
                "DELETE FROM identity_link_requests WHERE token_hash=?", (self._hash(token),)
            )
            result = await self.db.query_one(
                "SELECT person_a,person_b,created_at FROM identity_links WHERE person_a=? AND person_b=?",
                (person_a, person_b),
            )
        return result

    async def unlink(self, person_id: str, channel_key: str) -> int:
        """从当前身份解除所有直接关联；历史记录及人物绑定保持原样。"""
        async with self.db.transaction():
            await self._authenticate(person_id, channel_key)
            count = await self.db.execute_mod(
                "DELETE FROM identity_links WHERE person_a=? OR person_b=?", (person_id, person_id)
            )
            await self.db.execute(
                "DELETE FROM identity_link_requests WHERE person_id=?", (person_id,)
            )
        return count
