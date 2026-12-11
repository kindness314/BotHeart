"""自我演变账本与第一人称体感层。

职责：
- 自动记录 BotHeart 真实的运行顺畅度、阅读/成长积累与能力变化快照（不编造、不表演）；
- 支持记录人话版成长/升级里程碑（让「心」真切知道自己最近哪里变好了）；
- 将客观指标对比翻译为温和、简短的第一人称体感摘要，供私聊动态上下文与 self_state 使用。
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from pathlib import Path

from botheart.core.db import DB
from botheart.memory.experience import valid_experience_sql

log = logging.getLogger(__name__)

_SNAPSHOT_MIN_INTERVAL_S = 6 * 3600
_FELT_CACHE_TTL_S = 300.0
_MAX_SNAPSHOTS = 90


class SelfEvolution:
    def __init__(self, db: DB) -> None:
        self.db = db
        self._felt_cache: tuple[float, str] | None = None

    def invalidate_cache(self) -> None:
        self._felt_cache = None

    async def _db_size_kb(self) -> int:
        raw_path = getattr(self.db, "path", "") or ""
        if not raw_path or str(raw_path) == ":memory:":
            return 0
        try:
            return int(Path(raw_path).stat().st_size // 1024)
        except OSError:
            return 0

    async def _tool_counts(self, start_ts: float, end_ts: float) -> tuple[int, int]:
        try:
            row = await self.db.query_one(
                "SELECT "
                "COALESCE(SUM(CASE WHEN outcome='succeeded' THEN 1 ELSE 0 END), 0) AS ok_cnt, "
                "COALESCE(SUM(CASE WHEN outcome IN ('failed','denied') THEN 1 ELSE 0 END), 0) AS fail_cnt "
                "FROM experiences e WHERE actor='tool' AND occurred_at >= ? AND occurred_at < ? AND "
                + valid_experience_sql("e"),
                (start_ts, end_ts),
            )
            if row:
                return int(row["ok_cnt"] or 0), int(row["fail_cnt"] or 0)
        except Exception:
            log.debug("统计工具顺畅度失败", exc_info=True)
        return 0, 0

    async def _current_metrics(self) -> dict:
        now = time.time()
        ok_24h, fail_24h = await self._tool_counts(now - 86400, now + 1)

        async def _count(sql: str, params: tuple = ()) -> int:
            try:
                row = await self.db.query_one(sql, params)
                return int(row["c"] or 0) if row else 0
            except Exception:
                return 0

        adopted_reflections = await _count(
            "SELECT COUNT(*) AS c FROM reading_reflections WHERE decision='adopt' AND answer != ''"
        )
        autonomous_reads = await _count(
            "SELECT COUNT(*) AS c FROM reading_events WHERE kind='autonomous_reflection'"
        )
        recent_autonomous_reads = await _count(
            "SELECT COUNT(*) AS c FROM reading_events WHERE kind='autonomous_reflection' AND created_at >= ?",
            (now - 7 * 86400,),
        )
        active_growth = await _count("SELECT COUNT(*) AS c FROM growth_items WHERE status='active'")
        active_memories = await _count("SELECT COUNT(*) AS c FROM memories WHERE status='active'")
        db_size_kb = await self._db_size_kb()
        return {
            "now": now,
            "tool_ok_24h": ok_24h,
            "tool_fail_24h": fail_24h,
            "adopted_reflections": adopted_reflections,
            "autonomous_reads": autonomous_reads,
            "recent_autonomous_reads": recent_autonomous_reads,
            "active_growth": active_growth,
            "active_memories": active_memories,
            "db_size_kb": db_size_kb,
        }

    async def record_snapshot(self, capabilities: dict | None = None, *, force: bool = False) -> dict | None:
        """采样并持久化一条演变快照（默认每 6 小时最多一条，自动修剪旧记录）。"""
        now = time.time()
        if not force:
            latest = await self.db.query_one(
                "SELECT created_at FROM self_evolution_snapshots ORDER BY created_at DESC LIMIT 1"
            )
            if latest and now - float(latest["created_at"] or 0.0) < _SNAPSHOT_MIN_INTERVAL_S:
                return None
        m = await self._current_metrics()
        snap_id = uuid.uuid4().hex
        cap_json = json.dumps(capabilities or {}, ensure_ascii=False, sort_keys=True)
        await self.db.execute(
            "INSERT INTO self_evolution_snapshots("
            "id, created_at, tool_ok_24h, tool_fail_24h, adopted_reflections, autonomous_reads, "
            "active_growth, active_memories, db_size_kb, capabilities_json"
            ") VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                snap_id,
                now,
                m["tool_ok_24h"],
                m["tool_fail_24h"],
                m["adopted_reflections"],
                m["autonomous_reads"],
                m["active_growth"],
                m["active_memories"],
                m["db_size_kb"],
                cap_json,
            ),
        )
        await self.db.execute(
            "DELETE FROM self_evolution_snapshots WHERE id NOT IN ("
            "SELECT id FROM self_evolution_snapshots ORDER BY created_at DESC LIMIT ?)",
            (_MAX_SNAPSHOTS,),
        )
        self.invalidate_cache()
        return {"id": snap_id, "created_at": now, **m}

    async def add_milestone(
        self, summary: str, *, category: str = "upgrade", source: str = "owner"
    ) -> dict:
        """记录一条人话版自我变化/升级里程碑（7 天内同文自动去重）。"""
        clean = " ".join((summary or "").strip().split())[:240]
        if not clean:
            raise ValueError("里程碑内容不能为空")
        cat = (category or "upgrade").strip().lower()
        if cat not in {"upgrade", "reading", "recovery", "growth"}:
            cat = "upgrade"
        src = (source or "owner").strip().lower() or "owner"
        now = time.time()
        existing = await self.db.query_one(
            "SELECT * FROM self_evolution_milestones WHERE summary=? AND created_at >= ? ORDER BY created_at DESC LIMIT 1",
            (clean, now - 7 * 86400),
        )
        if existing:
            return dict(existing)
        mid = uuid.uuid4().hex
        await self.db.execute(
            "INSERT INTO self_evolution_milestones(id, category, summary, source, created_at) VALUES(?,?,?,?,?)",
            (mid, cat, clean, src, now),
        )
        self.invalidate_cache()
        return {"id": mid, "category": cat, "summary": clean, "source": src, "created_at": now}

    async def list_milestones(self, *, limit: int = 8, within_days: int = 14) -> list[dict]:
        cap = max(1, min(int(limit), 30))
        if within_days > 0:
            cutoff = time.time() - int(within_days) * 86400
            rows = await self.db.query(
                "SELECT id, category, summary, source, created_at FROM self_evolution_milestones "
                "WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
                (cutoff, cap),
            )
        else:
            rows = await self.db.query(
                "SELECT id, category, summary, source, created_at FROM self_evolution_milestones "
                "ORDER BY created_at DESC LIMIT ?",
                (cap,),
            )
        return [dict(r) for r in rows]

    async def status_summary(self) -> dict:
        """汇总真实运行顺畅度对比（近 24h vs 前 7 天）与近期成长变化。"""
        m = await self._current_metrics()
        now = m["now"]
        ok_24h, fail_24h = m["tool_ok_24h"], m["tool_fail_24h"]
        total_24h = ok_24h + fail_24h
        ok_prev, fail_prev = await self._tool_counts(now - 8 * 86400, now - 86400)
        total_prev = ok_prev + fail_prev
        rate_24h = round(ok_24h / total_24h, 3) if total_24h else None
        rate_prev = round(ok_prev / total_prev, 3) if total_prev else None

        if total_24h == 0:
            trend = "quiet"
        elif fail_24h == 0 and ok_24h >= 2:
            trend = "smoother" if (rate_prev is None or rate_prev < 0.95) else "steady"
        elif rate_24h is not None and rate_prev is not None and rate_24h >= rate_prev + 0.12:
            trend = "smoother"
        elif fail_24h >= 3 and rate_24h is not None and rate_24h < 0.6:
            trend = "rougher"
        else:
            trend = "steady"

        baseline = await self.db.query_one(
            "SELECT * FROM self_evolution_snapshots WHERE created_at <= ? ORDER BY created_at DESC LIMIT 1",
            (now - 86400,),
        )
        if baseline is None:
            baseline = await self.db.query_one(
                "SELECT * FROM self_evolution_snapshots ORDER BY created_at ASC LIMIT 1"
            )
        adopted_delta = (
            max(0, m["adopted_reflections"] - int(baseline["adopted_reflections"] or 0))
            if baseline is not None
            else 0
        )
        milestones = await self.list_milestones(limit=5, within_days=14)
        return {
            "fluency": {
                "trend": trend,
                "ok_24h": ok_24h,
                "fail_24h": fail_24h,
                "rate_24h": rate_24h,
                "ok_prev_7d": ok_prev,
                "fail_prev_7d": fail_prev,
                "rate_prev_7d": rate_prev,
            },
            "growth": {
                "adopted_reflections": m["adopted_reflections"],
                "adopted_delta_recent": adopted_delta,
                "recent_autonomous_reads_7d": m["recent_autonomous_reads"],
                "active_growth_traits": m["active_growth"],
                "active_memories": m["active_memories"],
                "db_size_kb": m["db_size_kb"],
            },
            "recent_milestones": [item["summary"] for item in milestones],
        }

    async def felt_context(self) -> str:
        """生成 2–3 行温和的第一人称体感文本（5 分钟缓存，完全基于真实数据）。"""
        now = time.monotonic()
        if self._felt_cache is not None and now - self._felt_cache[0] < _FELT_CACHE_TTL_S:
            return self._felt_cache[1]
        summary = await self.status_summary()
        fluency = summary["fluency"]
        growth = summary["growth"]
        milestones = summary["recent_milestones"]

        lines: list[str] = []
        trend = fluency["trend"]
        if trend == "smoother":
            lines.append("- 最近这两天查东西、办事比前阵子顺手了不少，基本没怎么卡过壳。")
        elif trend == "rougher":
            lines.append("- 这两天干活有点钝，查东西或执行时碰上了几次卡壳。")
        elif trend == "steady" and fluency["ok_24h"] > 0:
            lines.append("- 这两天查东西、办提醒都挺顺的，没出什么幺蛾子。")

        if growth["recent_autonomous_reads_7d"] > 0 or growth["adopted_delta_recent"] > 0:
            lines.append("- 这阵子自己挑着读了些新内容，脑子里又多攒了点自己的想法。")

        if milestones:
            joined = "；".join(milestones[:3])
            lines.append(f"- 近期自己真实变好的地方：{joined}。")

        text = "\n".join(lines)
        self._felt_cache = (now, text)
        return text
