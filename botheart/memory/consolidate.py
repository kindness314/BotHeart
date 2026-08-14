"""记忆固化 — 对话摄取（启发式评分）+ 定期总结与衰减。"""
from __future__ import annotations

import json
import re
import time
from typing import Any

from botheart.config import settings
from botheart.core.db import DB
from botheart.logging import get_logger
from botheart.schemas.memory import MemoryEntry, MemoryKind

from botheart.memory.store import MemoryStore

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

# 衰减与清理规则：非 CORE 记忆每次 *0.97，低于 0.12 且创建超过 30 天删除
_DECAY_FACTOR = 0.97
_DELETE_IMPORTANCE = 0.12
_DELETE_AGE_DAYS = 30.0

# 本地总结 prompt（模块 D 的 prompts.py 由他人并行开发，此处自带等价的简单版本）
_CONSOLIDATION_PROMPT = """你是 BotHeart 的记忆整理助手。下面是一段对话记录，请从中提炼出值得长期记住的事实、偏好、习惯或重要事件，生成 2-4 条语义记忆。

要求：
1. 只输出一个 JSON 数组，不要任何额外文字或解释；
2. 数组元素格式为 {"content": "记忆内容，一句中文，第三人称客观描述", "importance": 0.0 到 1.0 之间的数字}；
3. 忽略寒暄、临时性话题和无关细节。

对话记录：
{transcript}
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


class MemoryConsolidator:
    """对话摄取（启发式评分落库）+ 定期固化（LLM 总结 + 记忆衰减）。"""

    def __init__(self, db: DB, store: MemoryStore, llm: Any) -> None:
        self.db = db
        self.store = store
        self.llm = llm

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
            if is_instruction:
                entry = MemoryEntry(
                    person_id=person_id,
                    kind=MemoryKind.CORE,
                    content=instruction_text or content,
                    importance=importance,
                    tags=["explicit"],
                    source_channel=channel_key,
                    source_message_id=source_msg_id,
                )
            else:
                entry = MemoryEntry(
                    person_id=person_id,
                    kind=MemoryKind.EPISODIC,
                    content=content,
                    importance=importance,
                    tags=[],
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
        """1) 新消息按通道分组交给 LLM 总结成 SEMANTIC 记忆（mock 模式跳过）；
        2) 非 CORE 记忆整体衰减，过弱过旧的删除。返回统计。"""
        stats = {"summarized": 0, "decayed": 0, "deleted": 0}

        last_ts = 0.0
        raw_ts = await self.db.kv_get("last_consolidated_ts")
        if raw_ts:
            try:
                last_ts = float(raw_ts)
            except ValueError:
                last_ts = 0.0

        rows = await self.db.query(
            "SELECT id, channel_key, role, content, ts FROM messages"
            " WHERE ts > ? AND archived=0 ORDER BY ts ASC",
            (last_ts,),
        )

        if rows and not self.llm.mock:
            max_ts = last_ts
            by_channel: dict[str, list[dict]] = {}
            for row in rows:
                by_channel.setdefault(row["channel_key"], []).append(row)
                max_ts = max(max_ts, row["ts"])
            for channel_key, msgs in by_channel.items():
                created = await self._summarize_channel(channel_key, msgs)
                stats["summarized"] += len(created)
            await self.db.kv_set("last_consolidated_ts", str(max_ts))
        # 衰减与清理（CORE 不衰减）
        now = time.time()
        decay_rows = await self.db.query(
            "SELECT id, created_at, importance FROM memories WHERE kind != ?",
            (MemoryKind.CORE.value,),
        )
        for row in decay_rows:
            importance = (row["importance"] or 0.0) * _DECAY_FACTOR
            age = now - (row["created_at"] or 0.0)
            if importance < _DELETE_IMPORTANCE and age > _DELETE_AGE_DAYS * 86400:
                await self.store.delete(row["id"])
                stats["deleted"] += 1
            else:
                await self.db.execute(
                    "UPDATE memories SET importance=? WHERE id=?",
                    (importance, row["id"]),
                )
                stats["decayed"] += 1

        log.info(
            "记忆固化完成：总结 %d 条，衰减 %d 条，删除 %d 条",
            stats["summarized"],
            stats["decayed"],
            stats["deleted"],
        )
        return stats

    async def _summarize_channel(self, channel_key: str, msgs: list[dict]) -> list[MemoryEntry]:
        """用 LLM 把一段通道对话总结成 2-4 条 SEMANTIC 记忆并落库（带来源消息证据）。"""
        transcript = "\n".join(f"{m['role']}: {m['content']}" for m in msgs)
        source_ids = ",".join(str(m["id"]) for m in msgs if m.get("id"))
        prompt = _CONSOLIDATION_PROMPT.format(transcript=transcript[:8000])
        try:
            raw = await self.llm.chat(
                [{"role": "user", "content": prompt}],
                model=settings.llm_think_model,
            )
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
            entry = MemoryEntry(
                person_id="global",
                kind=MemoryKind.SEMANTIC,
                content=content,
                importance=importance,
                tags=["consolidated"],
                source_channel=channel_key,
                source_message_id=source_ids,
            )
            await self.store.add(entry)
            created.append(entry)
        return created
