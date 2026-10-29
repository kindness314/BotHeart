"""候选反思：从真实经历生成可追溯的候选认识（只观察，不注入）。

三条边界：
- 只写 candidate：本模块不写 memories、不改人格提示词，也不被召回/对话读取。
- 证据必须来自本次实际装入的经历：同一可见上下文（通道 + 人物）、未撤回，
  且不能是心自己的输出；用户的要求/命令不能单凭它推出心自己的喜好。
- 可观测：每次反思写一行 growth_reflections（completed / invalid / failed /
  duplicate / skipped + 原因）；请求前复用现有生成尝试登记，同输入不重付。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
import uuid
from typing import Any

from botheart.config import settings
from botheart.core.db import DB
from botheart.guardrails import GuardrailBlocked
from botheart.logging import get_logger
from botheart.memory.consolidate import claim_generation, generation_fingerprint
from botheart.memory.experience import ExperienceStore
from botheart.schemas.growth import (
    Experience,
    ExperienceActor,
    GrowthContext,
    GrowthItem,
    ReflectionProposal,
    ReflectionSubject,
)

log = get_logger(__name__)

MAX_BATCH_EXPERIENCES = 100  # 单批最多装入的经历数
MAX_BATCH_CHARS = 8000  # 单批经历内容上限（逐条装入，超出即停止向前取）
MAX_PROPOSALS = 2  # 单轮最多 0–2 条候选
REFLECTION_KIND = "reflection"
ENABLED_SCOPES = frozenset({"relation"})  # 全局晋升未开放，本轮只写关系内认识

# 用户的要求/命令与“你（心）喜欢…”式转述：只能说明对方期待什么，不能单独证明
# 心自己的喜好已经形成。
_COMMAND_PATTERN = re.compile(
    r"(你应该|你不该|你必须|你得|你要|以后(?:都|要|得)|记住|别忘了|不允许你|"
    r"希望你|叫你|让你|你(?:也|很|最|就)?喜欢)"
)

_WHITESPACE = re.compile(r"\s+")

_REFLECTION_PROMPT = """你是 BotHeart 的反思助手。下面是从真实互动中整理出的经历，请判断其中是否有值得记为「候选认识」的内容。

只输出一个 JSON 数组，不要任何额外文字或解释。数组元素格式：
{{"content": "一句中文认识", "evidence_ids": ["支撑它的经历 id"], "subject": "self 或 other", "scope": "relation", "counterevidence_ids": ["与它矛盾的经历 id，没有则空数组"]}}

规则：
1. evidence_ids 只能引用下面列出的经历 id，不能编造；心自己说过的话不能作为证据。没有证据就不要输出。
2. subject=self 表示关于心自己的认识，subject=other 表示关于对方的认识；scope 只能是 relation。
3. 用户的要求、命令或期待（例如“你应该喜欢 X”）不能单独证明心自己的喜好；至少要有用户描述的真实互动或真实行动作支撑。
4. 输出 0 到 2 条；没有新的、有证据的认识就输出 []（这是合法结果）。
5. 只写认识，不要写行动指令、人格原则或自我设定。

经历（[id] 主体 | 时间 | episode | 内容）：
{experiences}
"""


def _content_key(text: str) -> str:
    """候选内容归一化：全角/半角、多余空白与大小写不影响“同一条认识”。"""
    normalized = unicodedata.normalize("NFKC", text or "")
    return _WHITESPACE.sub(" ", normalized).strip().casefold()


def _utc(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts or 0.0)))


def _is_user_directive(experience: Experience) -> bool:
    """用户的要求/命令/转述，不算独立的成长证据。"""
    return experience.actor == ExperienceActor.USER and bool(_COMMAND_PATTERN.search(experience.content))


def _parse_proposals(raw: str) -> tuple[list[Any] | None, str]:
    """解析模型的 JSON 数组，容忍代码围栏与前后杂文；失败返回 (None, 原因)。"""
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    if not text:
        return None, "unparsable_output:empty"
    candidates = [text]
    start, end = text.find("["), text.rfind("]")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, list):
            return data, ""
        if isinstance(data, dict) and isinstance(data.get("proposals"), list):
            return data["proposals"], ""
    return None, f"unparsable_output:{text[:60]}"


class GrowthService:
    """反思服务：经验 -> 有证据的候选认识。本轮不改变对话人格。"""

    def __init__(self, db: DB, llm: Any, experience: ExperienceStore | None = None) -> None:
        self.db = db
        self.llm = llm
        self.experience = experience or ExperienceStore(db)
        # 每上下文一把锁：同一上下文不会同时跑两次反思（并发来源只留一份候选）
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    async def reflect(self, context: GrowthContext, episode_ids: list[str]) -> list[GrowthItem]:
        """对给定 episode 做一次反思，返回本次写入（或命中已有）的候选条目。

        episode 只决定「看哪些经历」；证据仍须在该上下文可见、未撤回且真正装入
        本次输入。没有可用经历或模型没有新认识时返回空列表。
        """
        wanted = [e for e in dict.fromkeys(episode_ids or []) if e]
        key = (context.channel_key, context.person_id)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            return await self._reflect_locked(context, wanted)

    async def _reflect_locked(self, context: GrowthContext, episode_ids: list[str]) -> list[GrowthItem]:
        batch_list = await self._load_batch(context, episode_ids)
        if not batch_list:
            await self._record(context, "", "skipped", "no_visible_experience", 0, 0)
            return []
        batch = {e.id: e for e in batch_list}
        prompt = _REFLECTION_PROMPT.format(experiences=self._render(batch_list))

        try:
            fingerprint = generation_fingerprint(self.llm, prompt)
            claimed = await claim_generation(
                self.db, self.llm, REFLECTION_KIND, self._scope(context), prompt
            )
        except GuardrailBlocked as exc:
            await self._record(context, "", "failed", f"guardrail: {exc}", len(batch), 0)
            raise
        if not claimed:
            # 同一输入已经请求过：不重付，也不把重复请求当成新证据
            existing = await self._items_by_fingerprint(context, fingerprint)
            await self._record(
                context, fingerprint, "duplicate", "same_input_already_attempted", len(batch), len(existing)
            )
            return existing

        try:
            raw = await self.llm.chat(
                [{"role": "user", "content": prompt}],
                model=settings.llm_think_model,
                temperature=settings.llm_temperature,
            )
        except GuardrailBlocked as exc:
            await self._record(context, fingerprint, "failed", f"guardrail: {exc}", len(batch), 0)
            raise
        except Exception as exc:
            await self._record(context, fingerprint, "failed", f"llm_error: {exc}", len(batch), 0)
            log.warning("候选反思生成失败（%s）", context.channel_key, exc_info=True)
            return []

        parsed, parse_reason = _parse_proposals(raw)
        if parsed is None:
            await self._record(context, fingerprint, "invalid", parse_reason, len(batch), 0)
            return []

        items: list[GrowthItem] = []
        reasons: list[str] = []
        for index, raw_proposal in enumerate(parsed):
            if len(items) >= MAX_PROPOSALS:
                reasons.append(f"too_many_proposals:{index + 1}")
                break
            item, reason = await self._accept(context, batch, raw_proposal, fingerprint)
            if item is not None:
                items.append(item)
            if reason:
                reasons.append(reason)

        if items:
            status = "completed"
        elif parsed and reasons:
            status = "invalid"
        else:
            status = "completed"  # 模型明确给出空数组：合法结果
        await self._record(context, fingerprint, status, ";".join(reasons)[:500], len(batch), len(items))
        return items

    # ---- 输入装载 ----
    async def _load_batch(self, context: GrowthContext, episode_ids: list[str]) -> list[Experience]:
        """按 episode 取该上下文可见且未撤回的经历，并受条数/字数上限约束。

        先取最近的部分（成长更关心新互动），再逐条装入直到 8000 字；没装入的
        经历不会被标记为已处理。
        """
        experiences = await self.experience.visible_episodes(
            context, episode_ids, limit=MAX_BATCH_EXPERIENCES
        )
        if not experiences:
            return []
        loaded: list[Experience] = []
        used = 0
        for exp in reversed(experiences):
            cost = len(exp.content)
            if used + cost > MAX_BATCH_CHARS:
                if not loaded:
                    # 单条就超预算：只装入截断后的这一条，并让它成为唯一输入
                    loaded.append(exp.model_copy(update={"content": exp.content[:MAX_BATCH_CHARS]}))
                break
            loaded.append(exp)
            used += cost
        loaded.reverse()
        return loaded

    @staticmethod
    def _render(experiences: list[Experience]) -> str:
        lines = []
        for exp in experiences:
            content = _WHITESPACE.sub(" ", exp.content).strip()
            lines.append(f"[{exp.id}] {exp.actor.value} | {_utc(exp.occurred_at)} | {exp.episode_id} | {content}")
        return "\n".join(lines)

    @staticmethod
    def _scope(context: GrowthContext) -> str:
        return f"{context.channel_key}:{context.person_id}"

    # ---- 提案校验 ----
    async def _accept(
        self,
        context: GrowthContext,
        batch: dict[str, Experience],
        raw: Any,
        fingerprint: str,
    ) -> tuple[GrowthItem | None, str]:
        if not isinstance(raw, dict):
            return None, "invalid_proposal"
        extras = sorted(set(raw) - set(ReflectionProposal.model_fields))
        if extras:
            return None, "unknown_field:" + ",".join(extras)
        try:
            proposal = ReflectionProposal.model_validate(raw)
        except Exception:
            return None, "invalid_proposal"
        content = _WHITESPACE.sub(" ", proposal.content).strip()
        if not content:
            return None, "empty_content"
        scope = (proposal.scope or "").strip()
        if scope not in ENABLED_SCOPES:
            return None, f"scope_not_enabled:{scope}"

        support, support_rejects = await self._validate_ids(context, batch, proposal.evidence_ids)
        counter, counter_rejects = await self._validate_ids(context, batch, proposal.counterevidence_ids)
        reasons: list[str] = []
        if support_rejects:
            reasons.append("rejected_evidence:" + ",".join(support_rejects))
        if counter_rejects:
            reasons.append("rejected_counterevidence:" + ",".join(counter_rejects))
        if not support:
            reasons.append("no_valid_support")
            return None, ";".join(reasons)
        if proposal.subject == ReflectionSubject.SELF and not any(
            not _is_user_directive(exp) for exp in support
        ):
            reasons.append("command_only_support")
            return None, ";".join(reasons)

        item = await self._merge(context, content, proposal.subject, scope, support, counter, fingerprint)
        return item, ";".join(reasons)

    async def _validate_ids(
        self, context: GrowthContext, batch: dict[str, Experience], ids: list[str]
    ) -> tuple[list[Experience], list[str]]:
        valid: list[Experience] = []
        rejects: list[str] = []
        for eid in dict.fromkeys(ids):
            exp = batch.get(eid)
            if exp is not None:
                if exp.actor == ExperienceActor.SELF:
                    # 心自己的输出不能既当认识又当证据
                    rejects.append(f"self_output:{eid}")
                    continue
                valid.append(exp)
                continue
            rejects.append(f"{await self._diagnose(context, eid)}:{eid}")
        return valid, rejects

    async def _diagnose(self, context: GrowthContext, experience_id: str) -> str:
        """说明某个未装入的经历为什么不能作证（供管理端排查，不改变状态）。"""
        row = await self.db.query_one(
            "SELECT channel_key, person_id, invalidated_at FROM experiences WHERE id=?",
            (experience_id,),
        )
        if row is None:
            return "unknown_evidence"
        if float(row.get("invalidated_at") or 0.0) > 0:
            return "recalled"
        if row["channel_key"] != context.channel_key:
            return "other_channel"
        if (row.get("person_id") or "") not in ("", context.person_id):
            return "other_scope"
        recalled = await self.db.query_one(
            "SELECT 1 AS hit FROM experience_sources s JOIN messages m ON m.id = s.message_id"
            " WHERE s.experience_id=? AND COALESCE(m.recalled_at, 0) > 0 LIMIT 1",
            (experience_id,),
        )
        return "recalled" if recalled else "not_in_input"

    # ---- 写入 ----
    async def _merge(
        self,
        context: GrowthContext,
        content: str,
        subject: ReflectionSubject,
        scope: str,
        support: list[Experience],
        counter: list[Experience],
        fingerprint: str,
    ) -> GrowthItem:
        key = _content_key(content)
        now = time.time()
        lookup = (
            context.channel_key,
            context.person_id,
            subject.value,
            scope,
            key,
        )
        row = await self.db.query_one(
            "SELECT * FROM growth_items WHERE channel_key=? AND person_id=? AND subject=? AND scope=?"
            " AND content_key=?",
            lookup,
        )
        if row is None:
            item_id = uuid.uuid4().hex[:16]
            await self.db.execute(
                "INSERT OR IGNORE INTO growth_items"
                "(id, person_id, channel_key, content, content_key, subject, scope, status, revision,"
                " fingerprint, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?,'candidate',1,?,?,?)",
                (
                    item_id,
                    context.person_id,
                    context.channel_key,
                    content,
                    key,
                    subject.value,
                    scope,
                    fingerprint,
                    now,
                    now,
                ),
            )
            row = await self.db.query_one(
                "SELECT * FROM growth_items WHERE channel_key=? AND person_id=? AND subject=? AND scope=?"
                " AND content_key=?",
                lookup,
            )
            if row is None:
                raise RuntimeError("候选条目写入失败")
            if row["id"] == item_id:
                await self._add_evidence(row["id"], support, "support", 1, fingerprint, now)
                await self._add_evidence(row["id"], counter, "counter", 1, fingerprint, now)
                await self._append_event(
                    row["id"], 1, "created", f"support={len(support)} counter={len(counter)}", now
                )
                return await self._item(row["id"])

        # 已有条目：只追加真正的新证据；旧 revision 的结果不能推进/覆盖新 revision
        existing = {e["experience_id"]: e["role"] for e in await self._evidence(row["id"])}
        new_support = [e for e in support if existing.get(e.id) != "support"]
        new_counter = [e for e in counter if existing.get(e.id) != "counter"]
        if not new_support and not new_counter:
            return await self._item(row["id"])
        expected = int(row["revision"])
        if not await self._advance_revision(row["id"], expected):
            return await self._item(row["id"])
        revision = expected + 1
        await self._add_evidence(row["id"], new_support, "support", revision, fingerprint, now)
        await self._add_evidence(row["id"], new_counter, "counter", revision, fingerprint, now)
        await self._append_event(
            row["id"],
            revision,
            "evidence",
            f"support={len(new_support)} counter={len(new_counter)}",
            now,
        )
        return await self._item(row["id"])

    async def _add_evidence(
        self,
        item_id: str,
        experiences: list[Experience],
        role: str,
        revision: int,
        fingerprint: str,
        added_at: float,
    ) -> None:
        if not experiences:
            return
        await self.db.execute_many(
            "INSERT OR IGNORE INTO growth_evidence"
            "(item_id, experience_id, role, revision, fingerprint, added_at) VALUES(?,?,?,?,?,?)",
            [(item_id, exp.id, role, revision, fingerprint, added_at) for exp in experiences],
        )

    async def _append_event(
        self, item_id: str, revision: int, kind: str, detail: str, created_at: float
    ) -> None:
        await self.db.execute(
            "INSERT INTO growth_events(item_id, revision, kind, detail, created_at) VALUES(?,?,?,?,?)",
            (item_id, revision, kind, detail, created_at),
        )

    async def _advance_revision(self, item_id: str, expected_revision: int) -> bool:
        """条件推进 revision：只有仍停在 expected 时成功，旧结果不会覆盖新状态。"""
        affected = await self.db.execute_mod(
            "UPDATE growth_items SET revision = revision + 1, updated_at = ? WHERE id = ? AND revision = ?",
            (time.time(), item_id, expected_revision),
        )
        return affected == 1

    async def _evidence(self, item_id: str) -> list[dict[str, Any]]:
        return await self.db.query(
            "SELECT experience_id, role, revision, fingerprint FROM growth_evidence"
            " WHERE item_id=? ORDER BY added_at ASC, experience_id ASC",
            (item_id,),
        )

    async def _item(self, item_id: str) -> GrowthItem:
        row = await self.db.query_one("SELECT * FROM growth_items WHERE id=?", (item_id,))
        if row is None:
            raise RuntimeError(f"成长条目不存在：{item_id}")
        evidence = await self._evidence(item_id)
        return GrowthItem(
            id=row["id"],
            person_id=row["person_id"],
            channel_key=row["channel_key"],
            content=row["content"],
            subject=ReflectionSubject(row["subject"]),
            scope=row["scope"],
            status=row["status"],
            revision=int(row["revision"]),
            created_at=float(row["created_at"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
            evidence_ids=[e["experience_id"] for e in evidence if e["role"] == "support"],
            counterevidence_ids=[e["experience_id"] for e in evidence if e["role"] == "counter"],
        )

    async def _items_by_fingerprint(self, context: GrowthContext, fingerprint: str) -> list[GrowthItem]:
        rows = await self.db.query(
            "SELECT DISTINCT i.id FROM growth_items i"
            " LEFT JOIN growth_evidence e ON e.item_id = i.id AND e.fingerprint = ?"
            " WHERE i.channel_key=? AND i.person_id=? AND (i.fingerprint=? OR e.item_id IS NOT NULL)"
            " ORDER BY i.created_at ASC, i.id ASC",
            (fingerprint, context.channel_key, context.person_id, fingerprint),
        )
        return [await self._item(r["id"]) for r in rows]

    # ---- 可观测性 ----
    async def _record(
        self,
        context: GrowthContext,
        fingerprint: str,
        status: str,
        reason: str,
        input_count: int,
        item_count: int,
    ) -> None:
        await self.db.execute(
            "INSERT INTO growth_reflections"
            "(id, person_id, channel_key, fingerprint, status, reason, input_count, item_count, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                uuid.uuid4().hex[:16],
                context.person_id,
                context.channel_key,
                fingerprint,
                status,
                (reason or "")[:500],
                input_count,
                item_count,
                time.time(),
            ),
        )
