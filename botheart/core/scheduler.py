"""定时提醒调度器：后台轮询到期任务并经适配器发送到来源通道。

任务类型：
- once：一次性（run_at 时间戳），触发后置 done。
- daily：每天 HH:MM（time_of_day），用 last_fired_date 防同日重复触发。

提醒文本由 LLM 工具层把自然语言时间归一化成结构化参数，本模块不解析中文时间。
"""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime

from botheart.core.db import DB
from botheart.logging import get_logger
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    Platform,
    text_segment,
)

log = get_logger(__name__)

_TICK_SECONDS = 20  # 轮询间隔：提醒精度 ~20s，对 IM 场景足够


class SchedulerService:
    """定时提醒：due 任务经 AdapterRegistry 发回来源通道。"""

    def __init__(self, db: DB, adapters) -> None:
        self.db = db
        self.adapters = adapters
        self._task: asyncio.Task | None = None

    # ---- 增删查（插件工具层调用）----

    async def add_once(self, channel_key: str, run_at: float, content: str, created_by: str) -> str:
        """登记一次性提醒，返回任务 id。"""
        task_id = uuid.uuid4().hex[:8]
        await self.db.execute(
            "INSERT INTO scheduled_tasks(id, channel_key, kind, run_at, content, created_by, created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (task_id, channel_key, "once", run_at, content, created_by, time.time()),
        )
        return task_id

    async def add_daily(self, channel_key: str, time_of_day: str, content: str, created_by: str) -> str:
        """登记每日提醒（time_of_day 格式 HH:MM），返回任务 id。"""
        task_id = uuid.uuid4().hex[:8]
        await self.db.execute(
            "INSERT INTO scheduled_tasks(id, channel_key, kind, time_of_day, content, created_by, created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (task_id, channel_key, "daily", time_of_day, content, created_by, time.time()),
        )
        return task_id

    async def list_active(self, channel_key: str) -> list[dict]:
        """通道内全部进行中的提醒。"""
        return await self.db.query(
            "SELECT id, kind, run_at, time_of_day, content, created_by FROM scheduled_tasks"
            " WHERE channel_key=? AND status='active' ORDER BY created_at",
            (channel_key,),
        )

    async def cancel(self, task_id: str, channel_key: str) -> bool:
        """取消提醒（限本通道，防跨群误删）；返回是否命中。"""
        row = await self.db.query_one(
            "SELECT id FROM scheduled_tasks WHERE id=? AND channel_key=? AND status='active'",
            (task_id, channel_key),
        )
        if not row:
            return False
        await self.db.execute("UPDATE scheduled_tasks SET status='cancelled' WHERE id=?", (task_id,))
        return True

    # ---- 后台循环 ----

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop())
        log.info("定时提醒调度器已启动")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self._fire_due()
            except Exception:
                log.exception("提醒调度轮询失败")
            await asyncio.sleep(_TICK_SECONDS)

    async def _fire_due(self) -> None:
        now = time.time()
        today = datetime.now().strftime("%Y-%m-%d")
        hm_now = datetime.now().strftime("%H:%M")
        # once：到期即发
        once_rows = await self.db.query(
            "SELECT id, channel_key, content FROM scheduled_tasks"
            " WHERE status='active' AND kind='once' AND run_at<=?",
            (now,),
        )
        # daily：今日未到点或已触发则跳过
        daily_rows = await self.db.query(
            "SELECT id, channel_key, time_of_day, content FROM scheduled_tasks"
            " WHERE status='active' AND kind='daily' AND time_of_day<=? AND last_fired_date!=?",
            (hm_now, today),
        )
        for row in once_rows:
            await self._deliver(row["channel_key"], row["content"])
            await self.db.execute("UPDATE scheduled_tasks SET status='done' WHERE id=?", (row["id"],))
        for row in daily_rows:
            await self._deliver(row["channel_key"], row["content"])
            await self.db.execute(
                "UPDATE scheduled_tasks SET last_fired_date=? WHERE id=?", (today, row["id"])
            )

    async def _deliver(self, channel_key: str, content: str) -> None:
        """按 channel_key 还原通道并发送提醒文本。"""
        try:
            platform_s, ctype_s, cid = channel_key.split(":", 2)
            channel = ChatChannel(
                platform=Platform(platform_s),
                channel_type=ChannelType(ctype_s),
                channel_id=cid,
            )
        except ValueError:
            log.warning("提醒任务的通道 key 无法解析: %s", channel_key)
            return
        adapter = self.adapters.get(channel.platform) if self.adapters else None
        if adapter is None:
            log.warning("提醒无可用适配器，丢弃: %s", channel_key)
            return
        try:
            await adapter.send(channel, [text_segment(f"⏰ 提醒：{content}")])
        except Exception:
            # 发送失败不标记完成（下个周期重试），且不中断本批其余到期提醒
            # （否则异常穿透 _fire_due，同批其余提醒被跳过、status 不更新造成重发循环）
            log.warning("提醒发送失败 %s: %s", channel_key, content[:40], exc_info=True)
            return
        log.info("提醒已送达 %s: %s", channel_key, content[:40])
