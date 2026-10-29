"""主动对话调度器：唤醒时段内定时触发主动消息，带通道冷却与每日限频。"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Awaitable, Callable

from botheart.config import settings
from botheart.core.db import DB
from botheart.logging import get_logger
from botheart.schemas import ChannelType, ChatChannel, Person, Platform, PlatformBinding

log = get_logger(__name__)

# 同一通道触发后的冷却时间：取 settings.initiator_channel_cooldown_s（默认 3600 秒）


class Initiator:
    """主动对话调度器。

    每轮循环：
    1. 当前小时不在唤醒区间 [wake_hour, sleep_hour) → 跳过；
    2. 从 channels 表取最近活跃的通道，排除 60 分钟内已触发过的
       （kv 键 `init:{channel_key}` 记录时间戳）；
    3. 从 bindings 表找到该通道对应的 person；
    4. 检查 kv `init_count:{person.id}:{YYYY-MM-DD}` < max_per_day；
    5. 通过则调用 run_proactive(person, channel) 并记录 kv。

    run_proactive 由 main 注入（内部走编排器的主动消息生成），
    调度器只负责时机与限频。
    """

    def __init__(
        self,
        run_proactive: Callable[[Person, ChatChannel], Awaitable[bool]],
        interval_min: int,
        max_per_day: int,
        wake_hour: int,
        sleep_hour: int,
        db: DB | None = None,
    ) -> None:
        self.run_proactive = run_proactive
        self.interval_min = interval_min
        self.max_per_day = max_per_day
        self.wake_hour = wake_hour
        self.sleep_hour = sleep_hour
        # db 用于查询 channels/bindings 与 kv 限频；由 main 注入
        self.db = db
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        """启动后台调度任务。"""
        if self._task is not None:
            log.warning("Initiator 已在运行，忽略重复 start")
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="initiator-loop")
        log.info(
            "主动对话调度已启动: 每 %s 分钟一轮, 唤醒 %s:00~%s:00, 每日上限 %s 次",
            self.interval_min,
            self.wake_hour,
            self.sleep_hour,
            self.max_per_day,
        )

    async def stop(self) -> None:
        """停止后台调度任务（可安全重复调用）。"""
        if self._task is None:
            return
        self._stop_event.set()
        try:
            await asyncio.wait_for(self._task, timeout=10)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self._task.cancel()
        self._task = None
        log.info("主动对话调度已停止")

    async def _loop(self) -> None:
        """主循环：每轮执行一次检查，然后可中断地休眠 interval_min 分钟。"""
        while not self._stop_event.is_set():
            try:
                await self._run_round()
            except Exception:
                log.exception("主动对话轮询出错")
            try:
                # sleep 可被 stop 的 Event 立即打断
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self.interval_min * 60
                )
            except asyncio.TimeoutError:
                continue

    async def _run_round(self) -> None:
        """一轮调度检查：唤醒时段 + 通道冷却 + 每日限频后触发一次主动消息。"""
        if self.db is None:
            log.warning("Initiator 未配置 db，跳过本轮")
            return
        now = datetime.now()
        if not (self.wake_hour <= now.hour < self.sleep_hour):
            log.debug(
                "当前 %s 点不在唤醒区间 [%s, %s)，跳过",
                now.hour,
                self.wake_hour,
                self.sleep_hour,
            )
            return

        rows = await self.db.query(
            "SELECT key, platform, channel_type, channel_id FROM channels "
            "WHERE last_active > 0 ORDER BY last_active DESC LIMIT 20"
        )
        now_ts = time.time()
        for row in rows:
            key = row["key"]
            # 冷却：最近 60 分钟内触发过的通道跳过
            last_trigger = await self.db.kv_get(f"init:{key}")
            if last_trigger and now_ts - float(last_trigger) < settings.initiator_channel_cooldown_s:
                continue
            if row["channel_type"] == ChannelType.GROUP.value:
                continue  # 主动对话仅面向私聊绑定的人（群聊主动发消息会打扰群友，与「群聊默认仅 @回复」一致）
            person = await self._find_person(row["platform"], row["channel_id"])
            if person is None:
                continue
            # 每日限频
            day = now.strftime("%Y-%m-%d")
            count_key = f"init_count:{person.id}:{day}"
            count = int(await self.db.kv_get(count_key) or 0)
            if count >= self.max_per_day:
                log.debug("person %s 今日已触发 %s 次，达到上限", person.name, count)
                continue

            channel = ChatChannel(
                platform=Platform(row["platform"]),
                channel_type=ChannelType(row["channel_type"]),
                channel_id=row["channel_id"],
            )
            try:
                sent = await self.run_proactive(person, channel)
                if sent is False:
                    continue
            except Exception:
                log.exception("主动消息发送失败 person=%s channel=%s", person.name, key)
                await self.db.kv_set(f"init:{key}", str(now_ts))
                break  # 失败可能已计费，冷却后再处理，不伪记成功次数
            # 记录触发时间与每日计数
            await self.db.kv_set(f"init:{key}", str(now_ts))
            await self.db.kv_set(count_key, str(count + 1))
            log.info("主动消息已触发 person=%s channel=%s", person.name, key)
            break  # 每轮最多触发一个通道

    async def _find_person(self, platform: str, external_id: str) -> Person | None:
        """按平台 + 外部 id 从 bindings（join persons）找到对应 person。"""
        row = await self.db.query_one(
            "SELECT b.person_id, b.platform, b.external_id, b.name AS binding_name, b.is_owner, "
            "p.name AS person_name, p.note FROM bindings b "
            "JOIN persons p ON p.id = b.person_id "
            "WHERE b.platform = ? AND b.external_id = ?",
            (platform, external_id),
        )
        if row is None:
            return None
        return Person(
            id=row["person_id"],
            name=row["person_name"],
            note=row["note"],
            bindings=[
                PlatformBinding(
                    platform=Platform(row["platform"]),
                    external_id=row["external_id"],
                    name=row["binding_name"],
                    is_owner=bool(row["is_owner"]),
                )
            ],
        )
