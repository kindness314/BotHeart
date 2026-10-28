"""经历账本：幂等摄取、可见范围与撤回语义。

三条边界：
- 摄取只沿 messages 的 (ts, id) 稳定分页，按 source_key 唯一去重；重复运行不重建经历。
- 可见范围由 GrowthContext(person_id, channel_key) 决定，群聊读不到私聊来源。
- 历史压缩（archived=1）只代表退出短期历史，不影响证据效力；撤回（recalled_at>0）
  立即让关联经历失效。
"""
from __future__ import annotations

import time
import uuid
from typing import Any

from botheart.core.db import DB
from botheart.logging import get_logger
from botheart.schemas.growth import Experience, ExperienceActor, GrowthContext

log = get_logger(__name__)

EPISODE_GAP_SECONDS = 30 * 60  # 同一通道相邻互动间隔 ≤30 分钟属同一 episode

# messages.role → 经历主体。assistant 是心自己说的话，不能当成对方提供的事实。
_ACTOR_BY_ROLE = {
    "user": ExperienceActor.USER,
    "assistant": ExperienceActor.SELF,
    "self": ExperienceActor.SELF,
    "tool": ExperienceActor.TOOL,
}

_WATERMARK_KEY = "experience_capture_ts"


def experience_from_row(row: dict[str, Any]) -> Experience:
    return Experience(
        id=row["id"],
        source_key=row["source_key"],
        episode_id=row["episode_id"],
        actor=ExperienceActor(row["actor"]),
        person_id=row.get("person_id") or "",
        channel_key=row["channel_key"],
        content=row.get("content") or "",
        outcome=row.get("outcome") or "",
        occurred_at=float(row.get("occurred_at") or 0.0),
        invalidated_at=float(row.get("invalidated_at") or 0.0),
    )


class ExperienceStore:
    """经历存取：从消息摄取带来源的经历，按上下文给出可见、仍有效的经历。"""

    def __init__(self, db: DB) -> None:
        self.db = db

    # ---- 摄取 ----
    async def capture_messages(self, limit: int = 100) -> int:
        """按稳定分页摄取尚未登记的消息，返回本轮新增经历数。

        只处理迁移水位之后的新消息：旧 archived 无法区分“压缩”与“撤回”，不猜测回填。
        """
        if limit <= 0:
            return 0
        watermark = await self._watermark()
        rows = await self.db.query(
            "SELECT m.id, m.channel_key, m.role, m.content, m.ts, m.recalled_at"
            " FROM messages m"
            " WHERE m.ts IS NOT NULL AND m.ts > ?"
            " AND NOT EXISTS (SELECT 1 FROM experience_sources s WHERE s.message_id = m.id)"
            " ORDER BY m.ts ASC, m.id ASC LIMIT ?",
            (watermark, limit),
        )
        created = 0
        for row in rows:
            if await self._capture_message(row):
                created += 1
        if created:
            log.info("经历摄取 %d 条（水位 %.0f）", created, watermark)
        return created

    async def _watermark(self) -> float:
        value = await self.db.kv_get(_WATERMARK_KEY)
        try:
            return float(value) if value else 0.0
        except ValueError:
            return 0.0

    async def _capture_message(self, row: dict[str, Any]) -> bool:
        source_key = f"msg:{row['id']}"
        existing = await self.db.query_one("SELECT id FROM experiences WHERE source_key=?", (source_key,))
        if existing:
            # 上次中断只丢了来源关联：补上关联，不重建经历
            await self.db.execute(
                "INSERT OR IGNORE INTO experience_sources(experience_id, message_id) VALUES (?,?)",
                (existing["id"], row["id"]),
            )
            return False
        occurred_at = float(row["ts"])
        channel_key = row["channel_key"]
        recalled_at = float(row.get("recalled_at") or 0.0)
        experience_id = uuid.uuid4().hex[:16]
        await self.db.execute(
            "INSERT OR IGNORE INTO experiences"
            "(id, source_key, episode_id, actor, person_id, channel_key, content, outcome,"
            " occurred_at, invalidated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                experience_id,
                source_key,
                await self._episode_for(channel_key, occurred_at),
                _ACTOR_BY_ROLE.get(str(row["role"]), ExperienceActor.USER).value,
                await self._person_for(channel_key),
                channel_key,
                row.get("content") or "",
                "",
                occurred_at,
                recalled_at,  # 撤回先于摄取：直接记为已失效，不成为有效证据
            ),
        )
        await self.db.execute(
            "INSERT OR IGNORE INTO experience_sources(experience_id, message_id) VALUES (?,?)",
            (experience_id, row["id"]),
        )
        return True

    async def _episode_for(self, channel_key: str, occurred_at: float) -> str:
        """相邻互动间隔 ≤30 分钟复用已存 episode；否则新建。重启后仍沿数据库历史判定。"""
        row = await self.db.query_one(
            "SELECT episode_id, occurred_at FROM experiences"
            " WHERE channel_key=? AND occurred_at <= ?"
            " ORDER BY occurred_at DESC, id DESC LIMIT 1",
            (channel_key, occurred_at),
        )
        if row and occurred_at - float(row["occurred_at"]) <= EPISODE_GAP_SECONDS:
            return row["episode_id"]
        return uuid.uuid4().hex[:16]

    async def _person_for(self, channel_key: str) -> str:
        """经历的关系范围：私聊归属对方人物；群聊不归到某个人的名下。"""
        parts = channel_key.split(":", 2)
        if len(parts) != 3:
            return ""
        platform, channel_type, channel_id = parts
        if channel_type != "private":
            return ""
        row = await self.db.query_one(
            "SELECT person_id FROM bindings WHERE platform=? AND external_id=?",
            (platform, channel_id),
        )
        return row["person_id"] if row else ""

    # ---- 读取 ----
    async def visible(self, context: GrowthContext, limit: int = 100) -> list[Experience]:
        """该上下文可见且未撤回的经历（时间正序）。

        可见范围 = 同一通道 + 同一人物（群聊经历 person_id 为空，只在本通道可见）；
        任一来源消息已撤回，则整条经历不作为有效证据。
        """
        rows = await self.db.query(
            "SELECT e.* FROM experiences e"
            " WHERE e.channel_key = ?"
            " AND (e.person_id = ? OR e.person_id = '')"
            " AND COALESCE(e.invalidated_at, 0) = 0"
            " AND NOT EXISTS ("
            "   SELECT 1 FROM experience_sources s JOIN messages m ON m.id = s.message_id"
            "   WHERE s.experience_id = e.id AND COALESCE(m.recalled_at, 0) > 0)"
            " ORDER BY e.occurred_at ASC, e.id ASC LIMIT ?",
            (context.channel_key, context.person_id, limit),
        )
        return [experience_from_row(r) for r in rows]

    # ---- 撤回 ----
    async def recall_messages(self, channel_key: str, platform_message_id: str) -> int:
        """显式撤证：标记消息 recalled_at 并让关联经历失效，返回新标记的消息数。"""
        now = time.time()
        affected = await self.db.execute_mod(
            "UPDATE messages SET recalled_at=?"
            " WHERE channel_key=? AND platform_msg_id=?"
            " AND COALESCE(recalled_at, 0)=0",
            (now, channel_key, platform_message_id),
        )
        await self.db.execute(
            "UPDATE experiences SET invalidated_at=?"
            " WHERE COALESCE(invalidated_at, 0)=0 AND id IN ("
            "   SELECT s.experience_id FROM experience_sources s"
            "   JOIN messages m ON m.id = s.message_id"
            "   WHERE m.channel_key=? AND m.platform_msg_id=? AND COALESCE(m.recalled_at, 0) > 0)",
            (now, channel_key, platform_message_id),
        )
        return affected
