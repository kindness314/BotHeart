"""跨平台身份解析：外部账号 → Person。

QQ 群里的"我"和私聊里的"我"、Discord 里的"我"，绑定到同一个 Person，
从而共享人格与记忆 —— 这是"多对话共通"的基础。
"""
from __future__ import annotations

import logging
import time

from botheart.config import settings
from botheart.core.db import DB
from botheart.schemas.identity import Person, PlatformBinding
from botheart.schemas.message import Platform

log = logging.getLogger(__name__)


class IdentityResolver:
    def __init__(self, db: DB) -> None:
        self.db = db

    async def init(self) -> None:
        """按配置同步拥有者及其配对权限。"""
        await self.reconcile_owners(settings.owner_bindings())

    async def reconcile_owners(self, bindings) -> None:
        from botheart.identity.companion import CompanionDevices

        configured = set()
        for platform, account in bindings:
            try:
                configured.add((Platform(platform), account))
            except ValueError:
                log.warning("已忽略未知的拥有者绑定平台")
        devices = CompanionDevices(self.db)
        async with self.db.transaction():
            existing = await self.db.query('SELECT platform, external_id FROM bindings WHERE is_owner=1')
            for row in existing:
                key = (row['platform'], row['external_id'])
                if key not in configured:
                    await self.db.execute('UPDATE bindings SET is_owner=0 WHERE platform=? AND external_id=?', key)
                    await devices.revoke_from_qq(*key)
            for platform, account in configured:
                await self.resolve(platform, account)
                await self.db.execute('UPDATE bindings SET is_owner=1 WHERE platform=? AND external_id=?',
                                      (platform.value, account))

    async def resolve(self, platform: Platform, external_id: str, name: str = "") -> Person:
        """按平台账号解析 Person：不存在则自动创建。"""
        row = await self.db.query_one(
            "SELECT person_id, name, is_owner FROM bindings WHERE platform=? AND external_id=?",
            (platform.value, external_id),
        )
        now = time.time()
        if row:
            person = await self._load(row["person_id"])
            # 仅在昵称实际变化时更新，避免每条消息都写库（原名 row 里已有）
            if name and name != (row.get("name") or ""):
                await self.db.execute(
                    "UPDATE bindings SET name=? WHERE platform=? AND external_id=?",
                    (name, platform.value, external_id),
                )
            cutoff = now - 60
            if person.last_active_at <= cutoff:
                changed = await self.db.execute_mod(
                    'UPDATE persons SET last_active_at=? WHERE id=? AND COALESCE(last_active_at,0)<=?',
                    (now, person.id, cutoff),
                )
                if changed:
                    person.last_active_at = now
            return person
        async with self.db.transaction():
            existing = await self.db.query_one(
                'SELECT person_id FROM bindings WHERE platform=? AND external_id=?',
                (platform.value, external_id),
            )
            if existing:
                return await self._load(existing['person_id'])
            person = Person(name=name or external_id, created_at=now, last_active_at=now)
            await self.db.execute(
                'INSERT INTO persons(id, name, note, created_at, last_active_at) VALUES(?,?,?,?,?)',
                (person.id, person.name, person.note, now, now),
            )
            await self.db.execute(
                'INSERT INTO bindings(platform, external_id, person_id, name, is_owner) VALUES(?,?,?,?,0)',
                (platform.value, external_id, person.id, name),
            )
        log.info('新人物 %s (%s:%s)', person.name, platform.value, external_id)
        return person

    async def bind(self, person_id: str, platform: Platform, external_id: str, name: str = "") -> None:
        if platform == Platform.COMPANION:
            raise ValueError("不允许手动绑定 companion 平台账号")
        from botheart.identity.companion import CompanionDevices

        async with self.db.transaction():
            prior = await self.db.query_one(
                "SELECT person_id FROM bindings WHERE platform=? AND external_id=?",
                (platform.value, external_id),
            )
            await self.db.execute(
                "INSERT INTO bindings(platform, external_id, person_id, name, is_owner) VALUES(?,?,?,?,0) "
                "ON CONFLICT(platform, external_id) DO UPDATE SET "
                "person_id=excluded.person_id, name=excluded.name, "
                "is_owner=CASE WHEN bindings.person_id=excluded.person_id THEN bindings.is_owner ELSE 0 END",
                (platform.value, external_id, person_id, name),
            )
            if prior is not None and prior["person_id"] != person_id:
                await CompanionDevices(self.db).revoke_from_qq(platform.value, external_id)
        log.info("绑定 %s:%s -> %s", platform.value, external_id, person_id)

    async def unbind(self, person_id: str, platform: Platform, external_id: str) -> None:
        from botheart.identity.companion import CompanionDevices

        async with self.db.transaction():
            await self.db.execute(
                "DELETE FROM bindings WHERE platform=? AND external_id=? AND person_id=?",
                (platform.value, external_id, person_id),
            )
            if platform == Platform.COMPANION:
                await self.db.execute("DELETE FROM companion_devices WHERE channel_id=?", (external_id,))
            else:
                await CompanionDevices(self.db).revoke_from_qq(platform.value, external_id)

    async def get_person(self, person_id: str) -> Person | None:
        return await self._load(person_id)

    async def list_persons(self) -> list[dict]:
        rows = await self.db.query(
            "SELECT p.*, (SELECT COUNT(*) FROM memories m WHERE m.person_id=p.id) AS memory_count "
            "FROM persons p ORDER BY p.last_active_at DESC"
        )
        if not rows:
            return []
        binding_rows = await self.db.query(
            "SELECT person_id, platform, external_id, name, is_owner FROM bindings"
        )
        by_person: dict[str, list[PlatformBinding]] = {}
        for b in binding_rows:
            try:
                plat = Platform(b["platform"])
            except ValueError:
                continue
            by_person.setdefault(b["person_id"], []).append(
                PlatformBinding(
                    platform=plat,
                    external_id=b["external_id"],
                    name=b["name"] or "",
                    is_owner=bool(b["is_owner"]),
                )
            )
        out = []
        for r in rows:
            person = Person(
                id=r["id"],
                name=r["name"],
                note=r["note"] or "",
                bindings=by_person.get(r["id"], []),
                created_at=r["created_at"],
                last_active_at=r["last_active_at"],
            )
            out.append({**person.model_dump(), "memory_count": r["memory_count"]})
        return out

    async def is_owner(self, platform: Platform, external_id: str) -> bool:
        row = await self.db.query_one(
            "SELECT is_owner FROM bindings WHERE platform=? AND external_id=?",
            (platform.value, external_id),
        )
        return bool(row and row["is_owner"])

    async def _load(self, person_id: str) -> Person | None:
        row = await self.db.query_one("SELECT * FROM persons WHERE id=?", (person_id,))
        if not row:
            return None
        binds = await self.db.query(
            "SELECT platform, external_id, name, is_owner FROM bindings WHERE person_id=?",
            (person_id,),
        )
        bindings = [
            PlatformBinding(
                platform=Platform(b["platform"]),
                external_id=b["external_id"],
                name=b["name"] or "",
                is_owner=bool(b["is_owner"]),
            )
            for b in binds
        ]
        return Person(
            id=row["id"],
            name=row["name"],
            note=row["note"] or "",
            bindings=bindings,
            created_at=row["created_at"],
            last_active_at=row["last_active_at"],
        )
