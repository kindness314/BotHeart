"""经历账本：幂等摄取、可见范围与撤回语义。

三条边界：
- 摄取按 messages 的 (ts, id) 稳定分页，按 source_key 唯一去重；重复运行不重建经历。
  迁移时 DB 用 `experience_skip=1` 标出迁移前已存在的消息，因此晚到（时间戳更小）的
  新消息也能被摄取，而旧历史不会被猜测回填。
- 可见范围由 GrowthContext(person_id, channel_key) 决定，群聊读不到私聊来源。
- 历史压缩（archived=1）只代表退出短期历史，不影响证据效力；撤回（recalled_at>0）
  立即让关联经历失效。
"""
from __future__ import annotations

import re
import time
import uuid
from typing import Any

from botheart.config import settings
from botheart.core.db import DB
from botheart.logging import get_logger
from botheart.schemas.growth import Experience, ExperienceActor, GrowthContext

log = get_logger(__name__)

EPISODE_GAP_SECONDS = 30 * 60  # 同一通道相邻互动间隔 ≤30 分钟属同一 episode
MAX_EPISODE_IDS = 500  # 单次按 episode 读取的上限（SQLite 变量上限内）

# 行动结局只有这三种：未执行、待审批、只生成未发生的一律不登记。
ACTION_OUTCOMES = frozenset({"succeeded", "failed", "denied"})

# messages.role → 经历主体。assistant 是心自己说的话，不能当成对方提供的事实。
_ACTOR_BY_ROLE = {
    "user": ExperienceActor.USER,
    "assistant": ExperienceActor.SELF,
    "self": ExperienceActor.SELF,
    "tool": ExperienceActor.TOOL,
}

# 一条 messages 行可能带多个平台消息 id（回复被拆成多条时以逗号分隔），
# 撤回任一平台消息都要能命中该行。
PLATFORM_ID_MATCH = "(COALESCE({column}, '') <> '' AND instr(',' || {column} || ',', ',' || ? || ',') > 0)"

# 凭据边界：行动记录会带工具参数与返回内容，落库前抹掉认证头与密钥字面量。
_SECRET_PATTERNS = (
    (re.compile(r"(?i)(authorization\s*:\s*(?:bearer|qqbot)\s+)\S+"), r"\1***"),
    (re.compile(r"(?i)((?:bearer|qqbot)\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (
        re.compile(
            r"(?i)((?:api[_-]?key|access[_-]?token|token|secret|password|passwd|cookie)"
            r"[\"']?\s*[:=]\s*[\"']?)[^\s\"',;}]{6,}"
        ),
        r"\1***",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9._-]{12,}"), "sk-***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "github_pat_***"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "gh_***"),
    (re.compile(r"\bbh[dp]_[A-Za-z0-9_-]{20,}"), "bh_***"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "jwt.***"),
    (re.compile(r"(/确认关联\s+)[A-Za-z0-9_-]{20,}"), r"\1[关联码已隐藏]"),
)


def redact_secrets(text: str) -> str:
    """抹掉工具 payload 里的凭据字面量（API key、认证头、token、cookie）。"""
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def _is_private(channel_key: str) -> bool:
    parts = channel_key.split(":", 2)
    return len(parts) == 3 and parts[1] == "private"


def valid_experience_sql(alias: str = "e") -> str:
    """「仍可作证的经历」SQL 条件（供经历读取与成长证据共用）。

    有效 = 未被显式作废，且每个来源消息都仍存在、未被撤回。来源消息被删除
    （悬空来源关联）与撤回同样处理：经历内容可能来自已删除的私人内容，一律
    不可注入。没有来源关联的行动经历不受影响。
    """
    return (
        f" COALESCE({alias}.invalidated_at, 0) = 0"
        f" AND NOT EXISTS ("
        f"   SELECT 1 FROM experience_sources s"
        f"   LEFT JOIN messages m ON m.id = s.message_id"
        f"   WHERE s.experience_id = {alias}.id"
        f"   AND (m.id IS NULL OR COALESCE(m.recalled_at, 0) > 0 OR COALESCE(m.restored_at, 0) > 0))"
    )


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
        """按 (ts, id) 稳定分页摄取尚未登记的消息，返回本轮新增经历数。

        只要不是迁移前已存在的消息（`experience_skip=1`）、且未登记过来源，就会摄取；
        因此时间戳回退的晚到消息不会被边界漏掉。旧 archived 无法区分“压缩”与“撤回”，
        迁移前历史不猜测回填。
        """
        if limit <= 0:
            return 0
        rows = await self.db.query(
            "SELECT m.id, m.channel_key, m.role, m.content, m.ts, m.recalled_at"
            " FROM messages m"
            " WHERE m.ts IS NOT NULL AND COALESCE(m.experience_skip, 0) = 0 AND COALESCE(m.restored_at, 0) = 0"
            " AND NOT EXISTS ("
            "   SELECT 1 FROM experiences e JOIN experience_sources s ON s.experience_id = e.id"
            "   WHERE s.message_id = m.id AND e.source_key = 'msg:' || m.id"
            " )"
            " ORDER BY m.ts ASC, m.id ASC LIMIT ?",
            (limit,),
        )
        created = 0
        for row in rows:
            if await self._capture_message(row):
                created += 1
        if created:
            log.info("经历摄取 %d 条", created)
        return created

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
        episode_id = await self._episode_for(channel_key, occurred_at)
        person_id = await self._person_for(channel_key)
        async with self.db.transaction():
            live = await self.db.query_one(
                "SELECT 1 FROM messages WHERE id=? AND COALESCE(restored_at, 0)=0",
                (row["id"],),
            )
            if not live:
                return False
            existing = await self.db.query_one("SELECT id FROM experiences WHERE source_key=?", (source_key,))
            if existing:
                await self.db.execute(
                    "INSERT OR IGNORE INTO experience_sources(experience_id, message_id) VALUES (?,?)",
                    (existing["id"], row["id"]),
                )
                return False
            await self.db.execute(
                "INSERT OR IGNORE INTO experiences"
                "(id, source_key, episode_id, actor, person_id, channel_key, content, outcome,"
                " occurred_at, invalidated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    experience_id,
                    source_key,
                    episode_id,
                    _ACTOR_BY_ROLE.get(str(row["role"]), ExperienceActor.USER).value,
                    person_id,
                    channel_key,
                    "" if recalled_at > 0 else (row.get("content") or ""),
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
        if not _is_private(channel_key):
            return ""
        platform, _, channel_id = channel_key.split(":", 2)
        row = await self.db.query_one(
            "SELECT person_id FROM bindings WHERE platform=? AND external_id=?",
            (platform, channel_id),
        )
        return row["person_id"] if row else ""

    # ---- 行动 ----
    async def episode_at(self, channel_key: str, occurred_at: float) -> str:
        """某时刻在该通道应归属的 episode，供行动经历与对话经历对齐。"""
        return await self._episode_for(channel_key, occurred_at)

    async def record_action(
        self,
        *,
        source_key: str,
        context: GrowthContext,
        episode_id: str,
        name: str,
        outcome: str,
        content: str,
        source_message_ids: list[str],
    ) -> Experience | None:
        """登记一次真实发生的行动（工具调用/发送失败等）。

        actor 恒为 tool：工具调用与对话发送结果共用该主体，靠 name 区分（如
        send_message）。只接受 succeeded / failed / denied：待审批、未执行、只生成
        未发送的调用没有结局，不能登记成已完成行动。source_key 唯一的语义是同一调用
        重复登记不产生第二份证据（重复登记返回首次那条）。内容截断并抹掉凭据，可见
        范围仍由 GrowthContext 决定，不会变成全局公开事实。
        """
        if outcome not in ACTION_OUTCOMES:
            raise ValueError(f"非法的行动结局：{outcome}")
        if not source_key:
            raise ValueError("行动记录必须绑定 source_key")
        occurred_at = time.time()
        if not episode_id:
            episode_id = await self._episode_for(context.channel_key, occurred_at)
        # 群聊不归到某个人名下；私聊优先用调用方给的人物，其次按通道绑定解析
        person_id = (context.person_id or await self._person_for(context.channel_key)) if _is_private(
            context.channel_key
        ) else ""
        payload = redact_secrets(f"{name} {content}".strip())[: settings.memory_content_max_chars]
        clean_sources = [mid for mid in dict.fromkeys(source_message_ids or []) if mid]
        async with self.db.transaction():
            # 强制要求全部来源消息均为同通道当前有效原文（未撤回、未恢复查看、未删入回收站、非虚构/跨通道 ID）
            if clean_sources:
                ph = ",".join("?" for _ in clean_sources)
                valid_rows = await self.db.query(
                    f"SELECT id FROM messages WHERE channel_key=? AND id IN ({ph}) "
                    "AND COALESCE(recalled_at, 0) = 0 AND COALESCE(restored_at, 0) = 0",
                    (context.channel_key, *clean_sources),
                )
                if len(valid_rows) != len(clean_sources):
                    return None
                trashed = await self.db.query_one(
                    f"SELECT 1 FROM message_trash WHERE id IN ({ph}) LIMIT 1",
                    tuple(clean_sources),
                )
                if trashed is not None:
                    return None
            created = await self.db.execute_mod(
                "INSERT OR IGNORE INTO experiences"
                "(id, source_key, episode_id, actor, person_id, channel_key, content, outcome,"
                " occurred_at, invalidated_at) VALUES (?,?,?,?,?,?,?,?,?,0)",
                (
                    uuid.uuid4().hex[:16],
                    source_key,
                    episode_id,
                    ExperienceActor.TOOL.value,
                    person_id,
                    context.channel_key,
                    payload,
                    outcome,
                    occurred_at,
                ),
            )
            row = await self.db.query_one("SELECT * FROM experiences WHERE source_key=?", (source_key,))
            if row is None:
                return None
            if created:
                for message_id in clean_sources:
                    # 事务内关联真实存在的有效消息，确保后续撤回/删除可精确级联失效
                    await self.db.execute_mod(
                        "INSERT OR IGNORE INTO experience_sources(experience_id, message_id)"
                        " SELECT ?, id FROM messages WHERE id=?",
                        (row["id"], message_id),
                    )
        if created:
            log.info("行动经历: %s %s（%s）", name, outcome, context.channel_key)
        return experience_from_row(row)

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
            f" AND{valid_experience_sql('e')}"
            " ORDER BY e.occurred_at ASC, e.id ASC LIMIT ?",
            (context.channel_key, context.person_id, limit),
        )
        return [experience_from_row(r) for r in rows]

    async def visible_episodes(
        self, context: GrowthContext, episode_ids: list[str], limit: int = 100
    ) -> list[Experience]:
        """指定 episode 内可见且未撤回的经历：取最近 limit 条，按时间正序返回。

        与 visible() 共用同一可见性判定（通道 + 人物），只是限定 episode 并取最近部分；
        批次上限之外、未被装入的经历不会因此被标成已处理。
        """
        ids = [e for e in dict.fromkeys(episode_ids) if e][:MAX_EPISODE_IDS]
        if not ids or limit <= 0:
            return []
        placeholders = ",".join("?" for _ in ids)
        rows = await self.db.query(
            "SELECT e.* FROM experiences e"
            f" WHERE e.episode_id IN ({placeholders})"
            " AND e.channel_key = ?"
            " AND (e.person_id = ? OR e.person_id = '')"
            f" AND{valid_experience_sql('e')}"
            " ORDER BY e.occurred_at DESC, e.id DESC LIMIT ?",
            (*ids, context.channel_key, context.person_id, limit),
        )
        rows.reverse()
        return [experience_from_row(r) for r in rows]

    # ---- 撤回 ----
    async def recall_messages(self, channel_key: str, platform_message_id: str) -> int:
        """显式撤证：标记消息 recalled_at 并让关联经历失效，返回新标记的消息数。

        消息的 platform_msg_id 可能是逗号分隔的多个平台 id（拆条回复），撤回其中
        任一条都要命中整行；该行内容是实际发出的合并文本。
        """
        platform_message_id = (platform_message_id or "").strip()
        if not platform_message_id or "," in platform_message_id:
            return 0
        now = time.time()
        match = PLATFORM_ID_MATCH.format(column="platform_msg_id")
        affected = await self.db.execute_mod(
            f"UPDATE messages SET recalled_at=?"
            f" WHERE channel_key=? AND {match}"
            f" AND COALESCE(recalled_at, 0)=0",
            (now, channel_key, platform_message_id),
        )
        await self.db.execute(
            "UPDATE experiences SET invalidated_at=?"
            " WHERE COALESCE(invalidated_at, 0)=0 AND id IN ("
            "   SELECT s.experience_id FROM experience_sources s"
            "   JOIN messages m ON m.id = s.message_id"
            f"   WHERE m.channel_key=? AND {PLATFORM_ID_MATCH.format(column='m.platform_msg_id')}"
            "   AND COALESCE(m.recalled_at, 0) > 0)",
            (now, channel_key, platform_message_id),
        )
        return affected

    async def forget_messages(self, message_ids: list[str]) -> list[str]:
        """显式删除请求：物理清除消息与来源经历（含私人内容），返回受影响经历 id。

        与「记忆衰减」不同，这里不再保留副本：消息行、来源关联和经历行在同一事务
        内删除。删除后仍留在 `growth_evidence` 里的关联自然指向不存在的经历，
        读取路径按不可作证处理；调用方据此让关联成长条目显式退役（事件只记状态）。
        只删除消息（无经历）也允许，重复删除幂等。
        """
        ids = [m for m in dict.fromkeys(message_ids or []) if m]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        source_keys = [f"msg:{m}" for m in ids]
        key_placeholders = ",".join("?" for _ in source_keys)
        async with self.db.transaction():
            rows = await self.db.query(
                "SELECT DISTINCT experience_id AS id FROM experience_sources"
                f" WHERE message_id IN ({placeholders})"
                f" UNION SELECT id FROM experiences WHERE source_key IN ({key_placeholders})",
                (*ids, *source_keys),
            )
            experience_ids = [row["id"] for row in rows]
            if not experience_ids:
                await self.db.execute_mod(
                    f"DELETE FROM messages WHERE id IN ({placeholders})", tuple(ids)
                )
                return []
            exp_placeholders = ",".join("?" for _ in experience_ids)
            await self.db.execute_mod(
                f"DELETE FROM experience_sources WHERE message_id IN ({placeholders})"
                f" OR experience_id IN ({exp_placeholders})",
                (*ids, *experience_ids),
            )
            await self.db.execute_mod(
                f"DELETE FROM messages WHERE id IN ({placeholders})", tuple(ids)
            )
            await self.db.execute_mod(
                f"DELETE FROM experiences WHERE id IN ({exp_placeholders})", tuple(experience_ids)
            )
        log.info("删除请求：清除 %d 条消息、%d 条经历", len(ids), len(experience_ids))
        return experience_ids
