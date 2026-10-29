"""记忆固化 — 对话摄取（启发式评分）+ 定期总结与衰减。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from typing import Any

from botheart.config import settings
from botheart.core.db import DB
from botheart.core.llm import LLMClient
from botheart.logging import get_logger
from botheart.guardrails import GuardrailBlocked, get_guardrails
from botheart.schemas.memory import MemoryEntry, MemoryKind
from botheart.schemas.growth import GrowthContext

from botheart.memory.store import MemoryStore
from botheart.memory.experience import ExperienceStore

log = get_logger(__name__)

# 情绪词表：命中任一 +0.15
_EMOTION_WORDS = [
    "开心", "难过", "生气", "伤心", "烦", "累", "高兴",
    "讨厌", "喜欢", "爱", "谢谢", "对不起", "想", "记得", "忘了",
]
# 显式记住指令：命中 +0.4，且该记忆按说话人记为 CORE
_INSTRUCTION_PATTERNS = ["记住", "别忘了", "以后要"]

# 重要性阈值：低于该分数的用户消息不落库
_IMPORTANCE_THRESHOLD = 0.35

# 衰减与清理规则：非 CORE 记忆每次 *0.97，低于阈值且创建超龄删除
_DECAY_FACTOR = 0.97

# 本地总结 prompt：结构化记忆（含主题 subject，支持版本仲裁与按主题提取）
_CONSOLIDATION_PROMPT = """你是 BotHeart 的记忆整理助手。下面是一段对话记录，请从中提炼出值得长期记住的事实、偏好、习惯或重要事件，生成 2-4 条语义记忆。

要求：
1. 只输出一个 JSON 数组，不要任何额外文字或解释；
2. 数组元素格式：{{"content": "记忆内容，一句中文，第三人称客观描述", "subject": "本条记忆关于谁/什么（人名或事物名，如\"张三\"、\"工作\"、\"猫\"；难以归类时留空字符串）", "importance": 0.0 到 1.0 之间的数字}}；
3. 同主题的旧结论被新对话推翻时，新条目与旧条目使用相同 subject（系统会以新代旧，保证不错乱）；
4. 忽略寒暄、临时性话题和无关细节。

对话记录：
{transcript}
"""

# 画像生成 prompt：把某人的记忆聚合为结构化画像卡
_PROFILE_PROMPT = """你是 BotHeart 的画像整理助手。下面是关于「{name}」这个人的全部记忆，请生成一张结构化画像卡。

只输出一个 JSON 对象，不要任何额外文字，格式：
{{"summary": "60字以内的整体印象概括", "preferences": ["喜好/厌恶，每项一句话"], "relationships": ["与bot或他人的关系，每项一句话"], "important_facts": ["重要事实，每项一句话"], "recent_status": ["最近动态/近况，每项一句话，无则空数组"]}}

注意：只依据给出的记忆，不要臆造；没有的内容用空数组。

记忆：
{memories}
"""

def _score_text(text: str) -> tuple[float, bool, str]:
    """对单条用户消息做重要性启发式评分。

    疑问句 +0.2；情绪词命中 +0.15；长度 > 80 字符 +0.1；
    含"记住/别忘了/以后要" +0.4 并提取指令内容（该条记 CORE）。
    返回 (importance, is_instruction, instruction_text)。
    """
    stripped = text.strip()
    score = 0.0
    if stripped.endswith(("？", "?")):
        score += 0.2
    if any(w in stripped for w in _EMOTION_WORDS):
        score += 0.15
    if len(stripped) > 80:
        score += 0.1
    instruction_text = ""
    for pat in _INSTRUCTION_PATTERNS:
        idx = stripped.find(pat)
        if idx >= 0:
            score += 0.4
            rest = stripped[idx + len(pat):].lstrip("，,：: ")
            instruction_text = rest
            break
    return min(score, 1.0), bool(instruction_text), instruction_text


def _parse_summary(raw: str) -> list[dict]:
    """解析 LLM 返回的记忆 JSON 列表，容忍代码围栏与前后杂文。"""
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    candidates: list[str] = []
    if text:
        candidates.append(text)
    start, end = text.find("["), text.rfind("]")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, list):
            return [d for d in data if isinstance(d, dict)]
        if isinstance(data, dict) and isinstance(data.get("memories"), list):
            return [d for d in data["memories"] if isinstance(d, dict)]
    log.warning("无法解析 LLM 总结输出，已忽略: %s", raw[:120])
    return []


def _is_private_channel(channel_key: str) -> bool:
    """channel_key 形如 platform:type:id；只有 private 通道归属到某个人的关系范围。"""
    parts = channel_key.split(":", 2)
    return len(parts) == 3 and parts[1] == "private"


def generation_fingerprint(llm: Any, prompt: str, model: str | None = None) -> str:
    """生成请求指纹：供应商、模型、价格快照与完整输入都参与。

    同指纹 = 同一次可计费请求；调用方据此在请求前登记，避免崩溃/无效输出/供应商
    异常后无限重付同一输入。反思与记忆总结共用这一套判定。
    """
    think_model = model or settings.llm_think_model
    pricing = None
    if isinstance(llm, LLMClient):
        guards = get_guardrails()
        guards.check_open()
        guards.check_model(think_model)
        snapshot = guards.snapshot()
        pricing = [
            snapshot["cost_enabled"],
            [
                p
                for p in snapshot["prices"]
                if p["provider"].rstrip("/") == llm.base_url.rstrip("/")
                and p["model"] == think_model
                and p["operation"] == "chat"
            ],
        ]
    identity = json.dumps(
        [
            getattr(llm, "base_url", ""),
            getattr(llm, "api_key", ""),
            think_model,
            settings.llm_temperature,
            prompt,
            pricing,
        ],
        ensure_ascii=False,
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


async def claim_generation(
    db: DB, llm: Any, kind: str, scope: str, prompt: str, model: str | None = None
) -> bool:
    """请求前原子登记一次生成尝试；同一 (kind, scope, 指纹) 只付第一次。"""
    fingerprint = generation_fingerprint(llm, prompt, model)
    return bool(
        await db.execute_mod(
            "INSERT OR IGNORE INTO memory_generation_attempts(kind,scope,fingerprint,attempted_at)"
            " VALUES(?,?,?,?)",
            (kind, scope, fingerprint, time.time()),
        )
    )


class MemoryConsolidator:
    """对话摄取（启发式评分落库）+ 定期固化（LLM 总结 + 记忆衰减）。"""

    def __init__(
        self,
        db: DB,
        store: MemoryStore,
        llm: Any,
        experience: ExperienceStore | None = None,
        growth: Any = None,
    ) -> None:
        self.db = db
        self.store = store
        self.llm = llm
        # 经历账本与记忆同库：完整互动先进 experiences，再按阈值精选长期记忆
        self.experience = experience or ExperienceStore(db)
        # 反思服务：只产生 candidate，不进 memories/提示词（main 注入共享实例）
        self.growth = growth
        self._lock = asyncio.Lock()  # 防定时循环与 /梦境 并发固化导致重复摄取

    # ---- 对话摄取 ----
    async def ingest_conversation(
        self,
        channel_key: str,
        turns: list[dict],
        person_ids: set[str],
    ) -> list[MemoryEntry]:
        """对每轮用户消息做启发式评分，达到阈值的落库。

        "记住 X" 类指令记为 CORE 且归属说话人；其余高价值消息记 EPISODIC。
        返回本次新建的条目。
        """
        created: list[MemoryEntry] = []
        for turn in turns:
            if not isinstance(turn, dict):
                continue
            role = str(turn.get("role") or "").lower()
            if role and role not in ("user", "human"):
                continue  # 只处理用户消息
            content = str(turn.get("content") or "").strip()
            if not content:
                continue
            importance, is_instruction, instruction_text = _score_text(content)
            if importance < _IMPORTANCE_THRESHOLD:
                continue
            speaker = str(turn.get("sender_id") or turn.get("person_id") or "").strip()
            if not speaker and len(person_ids) == 1:
                speaker = next(iter(person_ids))
            person_id = speaker or "global"
            source_msg_id = str(turn.get("id") or "")
            if source_msg_id and await self.db.query_one(
                "SELECT id FROM memories WHERE source_channel=? AND source_message_id=? AND person_id=? LIMIT 1",
                (channel_key, source_msg_id, person_id),
            ):
                continue
            if is_instruction:
                entry = MemoryEntry(
                    person_id=person_id,
                    kind=MemoryKind.CORE,
                    importance=importance,
                    content=(instruction_text or content)[: settings.memory_content_max_chars],
                    source_channel=channel_key,
                    source_message_id=source_msg_id,
                )
            else:
                entry = MemoryEntry(
                    person_id=person_id,
                    kind=MemoryKind.EPISODIC,
                    importance=importance,
                    content=content[: settings.memory_content_max_chars],
                    source_channel=channel_key,
                    source_message_id=source_msg_id,
                )
            await self.store.add(entry)
            created.append(entry)
        if created:
            log.info("对话摄取 %s：新建 %d 条记忆", channel_key, len(created))
        return created

    # ---- 定期固化 ----
    async def run_consolidation(self) -> dict[str, int]:
        """1) 新消息启发式摄取（CORE/EPISODIC）+ LLM 语义总结（SEMANTIC，按说话人归属）；
        2) 非 CORE 记忆整体衰减，过弱过旧的删除，CORE 超上限归档最旧；
        3) 最近活跃人物的画像卡重新生成。返回统计。

        防重入锁：定时循环与 /梦境 手动触发可能并发，不加锁会同时读取
        游标、重复摄取同一批消息（重复记忆 + 重复 LLM 扣费）。
        """
        async with self._lock:
            return await self._run_consolidation_locked()

    async def _run_consolidation_locked(self) -> dict[str, int]:
        stats = {
            "ingested": 0,
            "summarized": 0,
            "decayed": 0,
            "deleted": 0,
            "profiles": 0,
            "reviewed": 0,
        }

        # 先在锁内把完整互动（双方原话）摄进经历账本，再做面向长期记忆的阈值精选：
        # 经历不设重要性门槛（“嗯”与“我在”都在），长期记忆仍按原规则只挑高价值用户消息。
        stats["experiences"] = await self.experience.capture_messages()

        last_ts = 0.0
        raw_ts = await self.db.kv_get("last_consolidated_ts")
        if raw_ts:
            try:
                last_ts = float(raw_ts)
            except ValueError:
                last_ts = 0.0

        rows = await self.db.query(
            "SELECT id, channel_key, role, sender_id, content, ts FROM messages"
            " WHERE ts > ? AND archived=0 AND channel_key NOT LIKE 'console:%' ORDER BY ts ASC",
            (last_ts,),
        )

        by_group: dict[tuple[str, str], list[dict]] = {}
        if rows:
            max_ts = last_ts
            # 按 (通道, 说话人) 分组：记忆归属说话人，私聊内容绝不写 global（防跨人泄露）
            for row in rows:
                max_ts = max(max_ts, row["ts"])
                if str(row.get("role") or "").lower() not in ("user", "human"):
                    continue  # 只处理用户消息（assistant 回复不参与归属）
                sender = str(row.get("sender_id") or "")
                if not sender:
                    continue
                by_group.setdefault((row["channel_key"], sender), []).append(row)
            for (channel_key, sender), msgs in by_group.items():
                person_id = await self._resolve_person(channel_key, sender)
                # 启发式摄取：高价值消息直接落库为 CORE/EPISODIC（归属说话人）
                for m in msgs:
                    m["sender_id"] = person_id
                ingested = await self.ingest_conversation(channel_key, msgs, {person_id})
                stats["ingested"] += len(ingested)
                # LLM 语义总结（SEMANTIC）；mock 模式跳过，避免产生垃圾记忆
                if not self.llm.mock:
                    created = await self._summarize_channel(channel_key, msgs, person_id)
                    stats["summarized"] += len(created)
            await self.db.kv_set("last_consolidated_ts", str(max_ts))

        # 反思 + 审查：每个可见上下文每轮最多一次；只对本次真正装入的经历建立指纹。
        # review 先形成/追加候选证据，再对够资格或出现反例的条目做状态判定
        # （无目标时不产生额外的审查请求）。mock 模式不做（模拟回复不是判断）；
        # 运行时开关关闭时整段短路，不产生任何反思/审查请求。
        if self.growth is not None and settings.growth_enabled and not self.llm.mock:
            stats["reviewed"] = await self._review_contexts(by_group, last_ts)

        # 衰减与清理（CORE 不衰减）
        now = time.time()
        decay_rows = await self.db.query(
            "SELECT id, created_at, importance FROM memories WHERE kind != ?",
            (MemoryKind.CORE.value,),
        )
        for row in decay_rows:
            importance = (row["importance"] or 0.0) * _DECAY_FACTOR
            age = now - (row["created_at"] or 0.0)
            if importance < settings.memory_delete_importance and age > settings.memory_delete_age_days * 86400:
                await self.store.delete(row["id"])
                stats["deleted"] += 1
            else:
                await self.db.execute(
                    "UPDATE memories SET importance=? WHERE id=?",
                    (importance, row["id"]),
                )
                stats["decayed"] += 1

        # CORE 容量上限：超过上限归档最旧的核心记忆（保留但不参与召回）
        core_rows = await self.db.query(
            "SELECT id FROM memories WHERE kind=? AND status='active'"
            " ORDER BY created_at DESC LIMIT -1 OFFSET ?",
            (MemoryKind.CORE.value, settings.memory_core_max),
        )
        if core_rows:
            ids = [r["id"] for r in core_rows]
            placeholders = ",".join("?" for _ in ids)
            await self.db.execute(
                f"UPDATE memories SET status='archived' WHERE id IN ({placeholders})",
                tuple(ids),
            )
            log.info("CORE 记忆超上限，归档 %d 条最旧", len(ids))

        # 画像卡更新：最近 7 天活跃且拥有记忆的人物
        active = await self.db.query(
            "SELECT id FROM persons WHERE last_active_at > ?", (now - 7 * 86400,)
        )
        active_ids = [r["id"] for r in active]
        if active_ids:
            try:
                stats["profiles"] = await self.update_profiles(active_ids)
            except GuardrailBlocked:
                raise
            except Exception:
                log.warning("画像卡更新失败", exc_info=True)

        log.info(
            "记忆固化完成：摄取 %d 条，总结 %d 条，衰减 %d 条，删除 %d 条，画像 %d 张，反思/审查 %d 条",
            stats["ingested"],
            stats["summarized"],
            stats["decayed"],
            stats["deleted"],
            stats["profiles"],
            stats["reviewed"],
        )
        return stats

    async def _review_contexts(self, by_group: dict[tuple[str, str], list[dict]], since: float) -> int:
        """对本轮有互动的上下文各做一轮「反思 + 审查」，返回触及的条目数。

        episode 取自该上下文自上次固化以来新摄取的经历；没有新经历就不调用。
        反思形成/追加候选证据，审查决定 candidate → active(trait) → retired；
        没有够资格或带反例的条目时不会产生额外的审查请求。失败只记日志，不影响
        记忆固化本身。只处理私聊上下文：群聊没有一对一关系，不形成成长条目。
        运行时开关 `settings.growth_enabled` 关闭时不会被调用（见 `run_consolidation`）。
        """
        touched = 0
        seen: set[tuple[str, str]] = set()
        for channel_key, sender in by_group:
            # 成长以一对一关系为粒度：群聊不是一个人，person_id 为空，条目永远没有
            # 注入对象（注入总带发言人 person.id），只会白花反思/审查费用，因此不反思。
            # 群聊经历仍照常摄进经历账本，只是不形成成长条目。
            if not _is_private_channel(channel_key):
                continue
            person_id = await self._resolve_person(channel_key, sender)
            key = (channel_key, person_id)
            if key in seen:
                continue
            seen.add(key)
            rows = await self.db.query(
                "SELECT DISTINCT episode_id FROM experiences"
                " WHERE channel_key=? AND (person_id=? OR person_id='') AND occurred_at >= ?"
                " ORDER BY occurred_at ASC",
                (channel_key, person_id, since),
            )
            episodes = [r["episode_id"] for r in rows]
            if not episodes:
                continue
            try:
                items = await self.growth.review(
                    GrowthContext(person_id=person_id, channel_key=channel_key), episodes
                )
            except GuardrailBlocked:
                raise
            except Exception:
                log.warning("成长反思/审查失败（%s）", channel_key, exc_info=True)
                continue
            touched += len(items)
        return touched

    async def _resolve_person(self, channel_key: str, sender_id: str) -> str:
        """把平台账号解析为 person_id；解析不到时用平台 id 兜底（绝不回退 global）。"""
        parts = channel_key.split(":")
        platform = parts[0] if parts else ""
        if len(parts) >= 3 and parts[1] == "private":
            ext = parts[2]
            row = await self.db.query_one(
                "SELECT person_id FROM bindings WHERE platform=? AND external_id=?",
                (platform, ext),
            )
            if row:
                return row["person_id"]
        row = await self.db.query_one(
            "SELECT person_id FROM bindings WHERE platform=? AND external_id=?",
            (platform, sender_id),
        )
        if row:
            return row["person_id"]
        return f"{platform}:{sender_id}"  # 平台 id 兜底，隔离安全

    async def _supersede_same_subject(self, person_id: str, kind: MemoryKind, subject: str) -> str:
        """同人同主题的旧 active 记忆标记 superseded（新代旧，保证不错乱），返回最新旧记忆 id。"""
        if not subject:
            return ""
        rows = await self.db.query(
            "SELECT id FROM memories WHERE person_id=? AND kind=? AND subject=? "
            "AND status='active' ORDER BY created_at DESC",
            (person_id, kind.value, subject),
        )
        if not rows:
            return ""
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        await self.db.execute(
            f"UPDATE memories SET status='superseded' WHERE id IN ({placeholders})",
            tuple(ids),
        )
        return ids[0]

    def _generation_fingerprint(self, prompt: str) -> str:
        return generation_fingerprint(self.llm, prompt)

    async def _claim_generation(self, kind: str, scope: str, prompt: str) -> bool:
        # 请求前原子登记：崩溃、无效输出和供应商异常都不能无限重付同一输入。
        return await claim_generation(self.db, self.llm, kind, scope, prompt)

    async def _summarize_channel(
        self, channel_key: str, msgs: list[dict], person_id: str
    ) -> list[MemoryEntry]:
        """用 LLM 把一段对话总结成 2-4 条 SEMANTIC 记忆并落库（归属说话人，带主题与来源证据）。"""
        transcript = "\n".join(f"{m['role']}: {m['content']}" for m in msgs)
        source_ids = ",".join(str(m["id"]) for m in msgs if m.get("id"))
        prompt = _CONSOLIDATION_PROMPT.format(transcript=transcript[:8000])
        if not msgs or not await self._claim_generation("summary", channel_key + ":" + person_id, prompt):
            return []
        try:
            raw = await self.llm.chat(
                [{"role": "user", "content": prompt}],
                model=settings.llm_think_model,
                temperature=settings.llm_temperature,
            )
        except GuardrailBlocked:
            raise
        except Exception:
            log.warning("LLM 总结失败（通道 %s），本次跳过", channel_key, exc_info=True)
            return []
        created: list[MemoryEntry] = []
        for item in _parse_summary(raw):
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            try:
                importance = float(item.get("importance", 0.5))
            except (TypeError, ValueError):
                importance = 0.5
            importance = max(0.0, min(1.0, importance))
            subject = str(item.get("subject") or "").strip()
            superseded_id = await self._supersede_same_subject(person_id, MemoryKind.SEMANTIC, subject)
            entry = MemoryEntry(
                person_id=person_id,
                kind=MemoryKind.SEMANTIC,
                content=content,
                importance=importance,
                tags=["consolidated"],
                source_channel=channel_key,
                source_message_id=source_ids,
                subject=subject,
                source_type="summary",
                confidence=importance,
                supersedes_id=superseded_id,
            )
            await self.store.add(entry)
            created.append(entry)
        return created

    # ---- 画像卡 ----
    async def update_profiles(self, person_ids: list[str]) -> int:
        """为给定人物生成/更新结构化画像卡（LLM 聚合其 active 记忆，带版本时间戳）。"""
        if not person_ids or self.llm.mock:
            return 0
        updated = 0
        for pid in person_ids:
            person = await self.db.query_one("SELECT name FROM persons WHERE id=?", (pid,))
            if not person:
                continue
            mem_rows = await self.db.query(
                "SELECT content, created_at FROM memories WHERE person_id=? AND status='active' "
                "ORDER BY created_at DESC, id DESC LIMIT 40",
                (pid,),
            )
            memories = "\n".join(f"- {r['content']}" for r in mem_rows)
            if not memories.strip():
                await self.db.execute("DELETE FROM person_profiles WHERE person_id=?", (pid,))
                continue
            prompt = _PROFILE_PROMPT.format(name=person["name"], memories=memories[:6000])
            fingerprint = self._generation_fingerprint(prompt)
            cached = await self.db.query_one(
                "SELECT profile_json,generated_at,source_ts FROM profile_generation_cache WHERE person_id=? AND fingerprint=?",
                (pid, fingerprint),
            )
            if cached:
                current = await self.db.query_one("SELECT profile_json FROM person_profiles WHERE person_id=?", (pid,))
                if not current or current["profile_json"] != cached["profile_json"]:
                    await self._save_profile(pid, cached["profile_json"], cached["generated_at"], cached["source_ts"])
                    updated += 1
                continue
            if not await self._claim_generation("profile", pid, prompt):
                continue
            try:
                raw = await self.llm.chat(
                    [{"role": "user", "content": prompt}],
                    model=settings.llm_think_model,
                    temperature=settings.llm_temperature,
                )
            except GuardrailBlocked:
                raise
            except Exception:
                log.warning("画像生成失败（person %s）", pid, exc_info=True)
                continue
            profile = self._parse_profile(raw)
            if not profile:
                continue
            generated_at = time.time()
            source_ts = float(mem_rows[0].get("created_at") or 0.0)
            profile_json = json.dumps(profile, ensure_ascii=False)
            await self.db.execute(
                "INSERT INTO profile_generation_cache(person_id,fingerprint,profile_json,generated_at,source_ts) VALUES(?,?,?,?,?)",
                (pid, fingerprint, profile_json, generated_at, source_ts),
            )
            await self._save_profile(pid, profile_json, generated_at, source_ts)
            updated += 1
        return updated

    async def _save_profile(self, pid: str, profile_json: str, generated_at: float, source_ts: float) -> None:
        summary = str(json.loads(profile_json).get("summary") or "")
        await self.db.execute(
            "INSERT INTO person_profiles(person_id,profile_json,summary,generated_at,source_ts) VALUES(?,?,?,?,?) "
            "ON CONFLICT(person_id) DO UPDATE SET profile_json=excluded.profile_json,summary=excluded.summary,"
            "generated_at=excluded.generated_at,source_ts=excluded.source_ts",
            (pid, profile_json, summary, generated_at, source_ts),
        )

    @staticmethod
    def _parse_profile(raw: str) -> dict:
        """解析画像 JSON，容忍代码围栏与杂文。"""
        text = raw.strip()
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                return {}
            if isinstance(data, dict):
                return data
        return {}
