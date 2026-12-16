"""定时提醒调度器：后台轮询到期任务并经适配器发送到来源通道。

任务类型：
- once：一次性（run_at 时间戳），触发后置 done。
- daily：每天 HH:MM（time_of_day），用 last_fired_date 防同日重复触发。
- recurring：按 ISO 星期循环，run_at 保存下一次触发时间戳。

提醒文本由 LLM 工具层把自然语言时间归一化成结构化参数，本模块不解析中文时间。
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import time
import uuid
from datetime import date, datetime, timedelta

from botheart.core.clock import from_ts, to_ts
from botheart.core.db import DB
from botheart.core.outbound_history import record_feature_message
from botheart.identity.bedtime_presence import should_suppress_bedtime_reminder
from botheart.logging import get_logger
from botheart.schemas.message import (
    ChannelType,
    ChatChannel,
    Platform,
    extract_text,
    text_segment,
)

log = get_logger(__name__)

_TICK_SECONDS = 20  # 轮询间隔：提醒精度 ~20s，对 IM 场景足够
_DELIVERY_RETRY_SECONDS = 3600
_EVERY_DAY = "1234567"
_ACTIVE_TASKS = "SELECT * FROM scheduled_tasks WHERE status='active'"

_SOURCE_LABELS = {'personal-agenda': '个人日程', 'ysu-agenda': '校园日程',
                  'ysu-personal-agenda': '个人日程调整', 'ysu': '课程提醒'}
_QQ_CALENDAR_ORIGINS = frozenset({'personal-agenda', 'ysu-agenda', 'ysu-personal-agenda', 'ysu'})


def reminder_source_label(origin: str) -> str:
    return _SOURCE_LABELS.get(origin, f'来源 {origin}') if origin else '手动提醒'


def _require_manual_reminder(row: dict) -> None:
    if origin := row['origin']:
        source = reminder_source_label(origin)
        destination = '原日程' if origin in {'personal-agenda', 'ysu-agenda', 'ysu-personal-agenda'} else '该来源'
        raise ValueError(f'这条提醒由{source}管理，请通过{destination}修改提醒。')


def _observe_creator(row: dict, action: str, actor: tuple[str, bool] | None) -> None:
    if actor is None:
        return
    actor_id, is_owner = actor
    creator_id = row['created_by_id']
    legacy_private = not creator_id and row['channel_key'].partition(':')[2].startswith('private:')
    if not is_owner and not legacy_private and (not creator_id or creator_id != actor_id):
        raise ValueError('只能修改或取消自己创建的提醒')


def _clock(value: str) -> str:
    return datetime.strptime(value, "%H:%M").strftime("%H:%M")


def _weekdays(values: list[int]) -> str:
    if not values or any(type(day) is not int or day not in range(1, 8) for day in values):
        raise ValueError("weekdays 必须包含 1 至 7 之间的星期编号")
    return "".join(str(day) for day in sorted(set(values)))


def _next_at(clock: str, weekdays: str, until: str, after: float, consumed: str = "") -> float | None:
    start = from_ts(after).date()
    if consumed:
        start = max(start, date.fromisoformat(consumed) + timedelta(days=1))
    limit = date.fromisoformat(until) if until else date.max
    when = datetime.strptime(clock, "%H:%M").time()
    for offset in range(8):
        day = start + timedelta(days=offset)
        if day > limit:
            break
        if str(day.isoweekday()) in weekdays:
            timestamp = to_ts(datetime.combine(day, when))
            if timestamp > after:
                return timestamp
    return None


def _pending_at(row: dict, now: float) -> float | None:
    if row["kind"] != "daily":
        return row["run_at"]
    today = from_ts(now).date()
    if row["last_fired_date"] != today.isoformat():
        return to_ts(datetime.combine(today, datetime.strptime(row["time_of_day"], "%H:%M").time()))
    return _next_at(row["time_of_day"], _EVERY_DAY, "", now, row["last_fired_date"])


class SchedulerService:
    """定时提醒：due 任务经 AdapterRegistry 发回来源通道。"""

    def __init__(self, db: DB, adapters) -> None:
        self.db = db
        self.adapters = adapters
        self._task: asyncio.Task | None = None
        self._in_flight: set[str] = set()
        self.source_permissions: dict[str, Callable[[str], Awaitable[bool]]] = {}

    # ---- 增删查（插件工具层调用）----

    async def replace_source(self, channel_key: str, origin: str, events: dict[str, tuple[float, str]],
                             valid_until: float, *, now: float) -> None:
        """Replace future occurrences of one source inside the caller's write transaction."""
        retained = set()
        for key, (run_at, content) in events.items():
            task_id = uuid.uuid5(uuid.NAMESPACE_URL, f"botheart:{origin}:{channel_key}:{key}").hex
            if run_at <= now:
                if now - run_at <= 120:
                    unchanged = await self.db.execute_mod(
                        "UPDATE scheduled_tasks SET valid_until=?,content=? WHERE id=? AND status IN ('active','claimed') AND run_at=?",
                        (valid_until, content, task_id, run_at),
                    )
                    if unchanged:
                        retained.add(task_id)
                continue
            retained.add(task_id)
            await self.db.execute(
                "INSERT INTO scheduled_tasks(id,channel_key,kind,run_at,content,created_at,origin,valid_until)"
                " VALUES(?,?,'source',?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET"
                " run_at=excluded.run_at,content=excluded.content,valid_until=excluded.valid_until,status='active'"
                " WHERE scheduled_tasks.status!='done' AND (scheduled_tasks.status!='claimed' OR scheduled_tasks.run_at!=excluded.run_at)",
                (task_id, channel_key, run_at, content, now, origin, valid_until),
            )
        active = await self.db.query(
            "SELECT id FROM scheduled_tasks WHERE status IN ('active','claimed') AND origin=? AND channel_key=?",
            (origin, channel_key),
        )
        for row in active:
            if row['id'] not in retained:
                await self.db.execute("UPDATE scheduled_tasks SET status='cancelled' WHERE id=?", (row['id'],))

    async def add_once(self, channel_key: str, run_at: float, content: str, created_by: str,
                       *, created_by_id: str = '') -> str:
        """登记一次性提醒，返回任务 id。"""
        task_id = uuid.uuid4().hex[:8]
        await self.db.execute(
            "INSERT INTO scheduled_tasks(id, channel_key, kind, run_at, content, created_by, created_at, created_by_id)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (task_id, channel_key, "once", run_at, content, created_by, time.time(), created_by_id),
        )
        return task_id

    async def add_daily(self, channel_key: str, time_of_day: str, content: str, created_by: str) -> str:
        """登记每日提醒（time_of_day 格式 HH:MM），返回任务 id。"""
        time_of_day = _clock(time_of_day)
        task_id = uuid.uuid4().hex[:8]
        await self.db.execute(
            "INSERT INTO scheduled_tasks(id, channel_key, kind, time_of_day, content, created_by, created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (task_id, channel_key, "daily", time_of_day, content, created_by, time.time()),
        )
        return task_id

    async def add_recurring(self, channel_key: str, clock: str, weekdays: list[int], until: str,
                            content: str, created_by: str, *, created_by_id: str = '') -> str:
        """登记由自然语言工具或业务插件提供的结构化循环规则。"""
        now = time.time()
        clock = _clock(clock)
        days = _weekdays(weekdays)
        until = date.fromisoformat(until).isoformat() if until else ""
        next_at = _next_at(clock, days, until, now)
        if next_at is None:
            raise ValueError("截止日前没有下一次提醒")
        task_id = uuid.uuid4().hex[:8]
        await self.db.execute(
            "INSERT INTO scheduled_tasks(id,channel_key,kind,run_at,time_of_day,weekdays,until_date,content,created_by,created_at,created_by_id)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, channel_key, "recurring", next_at, clock, days, until, content, created_by, now, created_by_id),
        )
        return task_id

    async def update(self, task_id: str, channel_key: str, *, clock: str | None = None,
                     weekdays: list[int] | None = None, until: str | None = None,
                     run_at: float | None = None, content: str | None = None,
                     actor: tuple[str, bool] | None = None) -> dict | None:
        now = time.time()
        async with self.db.transaction():
            row = await self.db.query_one(_ACTIVE_TASKS + " AND id=? AND channel_key=?", (task_id, channel_key))
            if row is None:
                return None
            _require_manual_reminder(row)
            _observe_creator(row, 'update', actor)
            kind = row["kind"]
            at, hhmm, days, end = row["run_at"], row["time_of_day"], row["weekdays"], row["until_date"]
            recurring_change = any(value is not None for value in (clock, weekdays, until))
            if run_at is not None:
                if kind != "once" or recurring_change or run_at <= now:
                    raise ValueError("一次性提醒须提供未来时间，且不能与循环参数混用")
                at = run_at
            elif recurring_change:
                if kind == "once":
                    raise ValueError("修改一次性提醒请提供 run_at")
                kind = "recurring"
                hhmm = _clock(clock) if clock is not None else hhmm
                days = _weekdays(weekdays) if weekdays is not None else days or _EVERY_DAY
                end = (date.fromisoformat(until).isoformat() if until else "") if until is not None else end
                consumed = "" if clock is not None and hhmm != row["time_of_day"] else row["last_fired_date"]
                at = _next_at(hhmm, days, end, now, consumed)
                # 排除已存在终态投递记录的候选时刻，防止「跳过→改时→改回」死锁在 (reminder_id, scheduled_at) 主键上
                while at is not None:
                    seen = await self.db.query_one(
                        "SELECT 1 FROM reminder_deliveries WHERE reminder_id=? AND scheduled_at=? LIMIT 1",
                        (task_id, at),
                    )
                    if seen is None:
                        break
                    at = _next_at(hhmm, days, end, now, from_ts(at).date().isoformat())
                if at is None:
                    raise ValueError("截止日前没有下一次提醒")
            content = row["content"] if content is None else content
            await self.db.execute(
                "UPDATE scheduled_tasks SET kind=?,run_at=?,time_of_day=?,weekdays=?,until_date=?,content=? WHERE id=?",
                (kind, at, hhmm, days, end, content, task_id),
            )
            row.update(kind=kind, run_at=at, time_of_day=hhmm, weekdays=days, until_date=end, content=content)
            row["next_at"] = _pending_at(row, now)
            return row

    async def skip_next(self, task_id: str, channel_key: str, *,
                        actor: tuple[str, bool] | None = None) -> tuple[float, float | None] | None:
        now = time.time()
        async with self.db.transaction():
            row = await self.db.query_one(_ACTIVE_TASKS + " AND id=? AND channel_key=?", (task_id, channel_key))
            if row is None:
                return None
            _require_manual_reminder(row)
            _observe_creator(row, 'skip_next', actor)
            if row["kind"] == "once":
                raise ValueError("一次性提醒请用取消；跳过适用于循环提醒")
            at = _pending_at(row, now)
            if at is None:
                raise ValueError("当前提醒没有待触发的下一次发生时间")
            day = from_ts(at).date().isoformat()
            following = _next_at(row["time_of_day"], row["weekdays"] or _EVERY_DAY,
                                 row["until_date"], now, day)
            await self._record_occurrence(row, at, now, "skipped", following)
            return at, following

    async def delivery_history(self, channel_key: str, start: float, end: float) -> list[dict]:
        origins = ['']
        for origin, permission in tuple(self.source_permissions.items()):
            if await permission(channel_key):
                origins.append(origin)
        placeholders = ','.join('?' for _ in origins)
        return await self.db.query(
            "SELECT d.reminder_id,d.scheduled_at,d.recorded_at,d.content,d.state,d.receipt"
            " FROM reminder_deliveries d JOIN scheduled_tasks t ON t.id=d.reminder_id AND t.channel_key=d.channel_key"
            f" WHERE d.channel_key=? AND t.origin IN ({placeholders}) AND ((d.scheduled_at>=? AND d.scheduled_at<?)"
            " OR (d.state IN ('sent','unknown','failed') AND d.recorded_at>=? AND d.recorded_at<?))"
            " ORDER BY d.scheduled_at DESC, d.reminder_id LIMIT 31",
            (channel_key, *origins, start, end, start, end),
        )

    async def list_active(self, channel_key: str) -> list[dict]:
        """通道内全部进行中的提醒。"""
        rows = await self.db.query(
            _ACTIVE_TASKS + " AND channel_key=? ORDER BY created_at",
            (channel_key,),
        )
        now = time.time()
        for row in rows:
            row["next_at"] = _pending_at(row, now)
        return rows

    async def reschedule_unknown_once(self, channel_key: str, task_id: str, requested_by: str) -> bool:
        """手动补发本会话最近一次不确定的普通提醒，保留原投递记录。"""
        async with self.db.transaction():
            row = await self.db.query_one(
                "SELECT d.content,d.scheduled_at FROM reminder_deliveries d"
                " JOIN scheduled_tasks t ON t.id=d.reminder_id"
                " WHERE d.channel_key=? AND d.reminder_id=? AND t.origin=''"
                " AND d.state='unknown' AND d.recorded_at>=? ORDER BY d.scheduled_at DESC LIMIT 1",
                (channel_key, task_id, time.time() - 86400),
            )
            if row is None:
                return False
            resend_id = uuid.uuid5(uuid.NAMESPACE_URL, f'botheart:resend:{channel_key}:{task_id}:{row["scheduled_at"]}').hex
            now = time.time()
            changed = await self.db.execute_mod(
                "INSERT OR IGNORE INTO scheduled_tasks(id,channel_key,kind,run_at,content,created_by,created_at)"
                " VALUES(?,?,'once',?,?,?,?)", (resend_id, channel_key, now, row['content'], requested_by, now),
            )
            return changed == 1

    async def cancel(self, task_id: str, channel_key: str, *, actor: tuple[str, bool] | None = None) -> bool:
        """取消本会话的手动提醒；有一次发送正在进行时返回 False。"""
        async with self.db.transaction():
            row = await self.db.query_one(_ACTIVE_TASKS + ' AND id=? AND channel_key=?', (task_id, channel_key))
            if row is None:
                return False
            _require_manual_reminder(row)
            if task_id in self._in_flight:
                return False
            _observe_creator(row, 'cancel', actor)
            changed = await self.db.execute_mod(
                "UPDATE scheduled_tasks SET status='cancelled' WHERE id=?", (task_id,),
            ) == 1
            return changed

    # ---- 后台循环 ----

    async def _recover_claimed(self) -> None:
        """启动时恢复因进程崩溃/中断滞留在 status='claimed' 的提醒任务。

        已有 unknown 投递记录的任务说明崩溃前可能已尝试发出，绝不删除 unknown 盲目重发；
        仅对尚无任何投递记录且仍在窗口内的任务恢复 active。
        """
        now = time.time()
        async with self.db.transaction():
            stuck = await self.db.query("SELECT id, channel_key, run_at, valid_until, origin FROM scheduled_tasks WHERE status='claimed'")
            for row in stuck:
                at = float(row["run_at"] or 0.0)
                valid_until = float(row["valid_until"] or 0.0)
                origin = row["origin"] or ""
                stale = (now > valid_until or now - at > 900) if origin else (now - at >= _DELIVERY_RETRY_SECONDS)
                existing_delivery = await self.db.query_one(
                    "SELECT state FROM reminder_deliveries WHERE reminder_id=? AND scheduled_at=? LIMIT 1",
                    (row["id"], at),
                )
                if stale or existing_delivery is not None:
                    await self.db.execute("UPDATE scheduled_tasks SET status='done' WHERE id=? AND status='claimed'", (row["id"],))
                else:
                    await self.db.execute("UPDATE scheduled_tasks SET status='active' WHERE id=? AND status='claimed'", (row["id"],))

    async def start(self) -> None:
        await self._recover_claimed()
        self._task = asyncio.create_task(self._loop())
        log.info("定时提醒调度器已启动")

    async def stop(self) -> None:
        if self._task:
            task, self._task = self._task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _loop(self) -> None:
        while True:
            try:
                await self._fire_due()
            except Exception:
                log.exception("提醒调度轮询失败")
            await asyncio.sleep(_TICK_SECONDS)

    async def _record_occurrence(self, row: dict, at: float, now: float, state: str,
                                 following: float | None, *, defer_finish: bool = False) -> bool:
        claimed = await self.db.execute_mod(
            "INSERT OR IGNORE INTO reminder_deliveries(reminder_id,channel_key,scheduled_at,recorded_at,content,state)"
            " VALUES(?,?,?,?,?,?)", (row["id"], row["channel_key"], at, now, row["content"], state),
        )
        if not claimed:
            # 同一时刻已有历史投递记录（如跳过后改回原时刻）：安全推进循环规则到下一次，防止永久卡死
            if not defer_finish and row["kind"] != "once":
                day = from_ts(at).date().isoformat()
                if following is not None:
                    await self.db.execute(
                        "UPDATE scheduled_tasks SET kind='recurring',run_at=?,weekdays=?,last_fired_date=? WHERE id=?",
                        (following, row["weekdays"] or _EVERY_DAY, day, row["id"]),
                    )
                else:
                    await self.db.execute("UPDATE scheduled_tasks SET status='done' WHERE id=?", (row["id"],))
            return False
        if defer_finish:
            await self.db.execute("UPDATE scheduled_tasks SET status='claimed' WHERE id=?", (row["id"],))
            return True
        day = from_ts(at).date().isoformat()
        if row["kind"] == "daily" and state != "skipped":
            await self.db.execute("UPDATE scheduled_tasks SET last_fired_date=? WHERE id=?", (day, row["id"]))
        elif row["kind"] != "once" and following is not None:
            await self.db.execute(
                "UPDATE scheduled_tasks SET kind='recurring',run_at=?,weekdays=?,last_fired_date=? WHERE id=?",
                (following, row["weekdays"] or _EVERY_DAY, day, row["id"]),
            )
        else:
            await self.db.execute("UPDATE scheduled_tasks SET status='done' WHERE id=?", (row["id"],))
        return True

    async def _fire_due(self) -> None:
        now = time.time()
        today = from_ts(now).date().isoformat()
        rows = await self.db.query(
            _ACTIVE_TASKS + " AND ((kind='daily' AND last_fired_date!=?) OR (kind IN ('once','recurring','source') AND run_at<=?))",
            (today, now),
        )
        for entry in rows:
            try:
                candidate_at = _pending_at(entry, now)
                if candidate_at is None or candidate_at > now:
                    continue
                await self._fire_occurrence(entry['id'], candidate_at, now, today)
            except Exception:
                log.exception('提醒触发异常: id=%s', entry.get('id'))

    async def _fire_occurrence(self, task_id: str, candidate_at: float, now: float, today: str) -> None:
        dispatch = False
        try:
            # Phase 1: read-only snapshot + network/permission checks OUTSIDE write transaction
            # so slow IMAP/adapter checks never hold SQLite BEGIN IMMEDIATE lock.
            pre_row = await self.db.query_one(_ACTIVE_TASKS + ' AND id=?', (task_id,))
            if pre_row is None or task_id in self._in_flight:
                return
            pre_at = _pending_at(pre_row, now)
            if pre_at != candidate_at:
                return
            pre_origin = pre_row['origin']
            pre_channel_key = pre_row['channel_key']
            pre_retry_offline = pre_origin in _QQ_CALENDAR_ORIGINS and pre_channel_key.startswith(('qq:', 'qqbot:'))
            if pre_retry_offline:
                now = time.time()
            pre_stale = (now > pre_row['valid_until'] or now - pre_at > 900) if pre_origin else (
                now - pre_at >= _DELIVERY_RETRY_SECONDS
            )
            pre_expired = bool(pre_row['until_date'] and today > pre_row['until_date'])
            pre_state = 'stale' if pre_stale else 'expired' if pre_expired else 'unknown'
            pre_channel = None
            pre_adapter = None
            if pre_state == 'unknown':
                permission = self.source_permissions.get(pre_origin) if pre_origin else None
                if pre_origin and (permission is None or not await permission(pre_channel_key)):
                    pre_state = 'blocked'
                else:
                    target_state, pre_channel, pre_adapter = await self._delivery_target(pre_channel_key)
                    if not pre_origin and target_state:
                        return
                    if pre_retry_offline and pre_channel is not None and pre_adapter is None:
                        return
                    if (pre_retry_offline or not pre_origin) and pre_adapter is not None:
                        connected = getattr(pre_adapter, 'connected', None)
                        if connected is None:
                            connected = (await pre_adapter.get_profile()).connected
                        if not connected:
                            return
                    pre_state = target_state or pre_state

            # Phase 2: short atomic write transaction to claim/record occurrence
            async with self.db.transaction():
                row = await self.db.query_one(_ACTIVE_TASKS + ' AND id=?', (task_id,))
                if row is None or task_id in self._in_flight:
                    return
                at = _pending_at(row, now)
                if at != candidate_at:
                    return
                origin = row['origin']
                channel_key = row['channel_key']
                retry_offline = origin in _QQ_CALENDAR_ORIGINS and channel_key.startswith(('qq:', 'qqbot:'))
                if retry_offline:
                    now = time.time()
                stale = (now > row['valid_until'] or now - at > 900) if origin else (
                    now - at >= _DELIVERY_RETRY_SECONDS
                )
                expired = row['until_date'] and today > row['until_date']
                claim_state = 'stale' if stale else 'expired' if expired else pre_state
                channel, adapter = pre_channel, pre_adapter
                if claim_state == 'unknown':
                    target_state, channel, adapter = await self._delivery_target(channel_key)
                    if not origin and target_state:
                        return
                    if retry_offline and channel is not None and adapter is None:
                        return
                    if (retry_offline or not origin) and adapter is not None:
                        if getattr(adapter, 'connected', True) is False:
                            return
                    claim_state = target_state or claim_state
                if claim_state == 'unknown' and not origin:
                    suppressed, suppress_reason = await should_suppress_bedtime_reminder(self.db, channel_key, row, now)
                    if suppressed:
                        claim_state = 'skipped'
                        log.info("早睡提醒联动跳过: id=%s channel=%s reason=%s", task_id, channel_key, suppress_reason)
                following = None
                if row['kind'] == 'recurring' and not expired:
                    following = _next_at(row['time_of_day'], row['weekdays'], row['until_date'], now)
                elif row['kind'] == 'daily' and claim_state == 'skipped' and not expired:
                    following = _next_at(row['time_of_day'], _EVERY_DAY, row['until_date'], now)
                defer_finish = retry_offline and claim_state == 'unknown'
                if not await self._record_occurrence(row, at, now, claim_state, following, defer_finish=defer_finish):
                    return
                if claim_state != 'unknown':
                    return
                # The claim advances a recurring rule, so its active status alone cannot exclude cancellation.
                self._in_flight.add(task_id)
                dispatch = True

            content = row['content']
            if not origin and now - at > 300:
                content = f'（原定 {from_ts(at):%H:%M}，迟到）{content}'
            state, receipt = await self._deliver(adapter, channel, content)
            async with self.db.transaction():
                if defer_finish and state == 'offline':
                    # No send was attempted. Release only this claim; a concurrent source edit
                    # can cancel the occurrence while the adapter is selecting how to send.
                    await self.db.execute(
                        'DELETE FROM reminder_deliveries WHERE reminder_id=? AND scheduled_at=?', (task_id, at),
                    )
                    await self.db.execute(
                        "UPDATE scheduled_tasks SET status='active' WHERE id=? AND status='claimed'", (task_id,),
                    )
                    return
                await self.db.execute(
                    'UPDATE reminder_deliveries SET state=?,receipt=?,recorded_at=? WHERE reminder_id=? AND scheduled_at=?',
                    ('failed' if state == 'offline' else state, receipt, time.time(), task_id, at),
                )
                if defer_finish:
                    await self.db.execute(
                        "UPDATE scheduled_tasks SET status='done' WHERE id=? AND run_at=? AND status IN ('claimed','cancelled','active')",
                        (task_id, at),
                    )
        finally:
            if dispatch:
                self._in_flight.remove(task_id)

    async def _delivery_target(self, channel_key: str):
        try:
            platform_s, ctype_s, cid = channel_key.split(":", 2)
            channel = ChatChannel(platform=Platform(platform_s), channel_type=ChannelType(ctype_s), channel_id=cid)
        except ValueError:
            return 'failed', None, None
        if channel.platform != Platform.CONSOLE and await self.db.kv_get(channel_key) != "0":
            return 'blocked', None, None
        adapter = self.adapters.get(channel.platform) if self.adapters else None
        if adapter is None:
            return 'failed', channel, None
        return '', channel, adapter

    async def _deliver(self, adapter, channel: ChatChannel, content: str) -> tuple[str, str]:
        text = f"⏰ 提醒：{content}"
        segments = [text_segment(text)]
        send = getattr(adapter, 'send_proactive', None) or adapter.send
        try:
            response = await send(channel, segments)
        except Exception:
            log.warning('提醒发送结果未知: %s', channel.key(), exc_info=True)
            return "unknown", ""
        if getattr(response, 'delivery_offline', False):
            return 'offline', ''
        if getattr(response, 'delivery_blocked', False):
            return 'blocked', ''
        receipt = getattr(response, "group_msg_id", "") or ""
        if (getattr(response, 'channel', None) == channel and not getattr(response, 'delivery_uncertain', False)
                and extract_text(getattr(response, 'segments', [])) == text.strip()
                and (receipt or channel.platform == Platform.CONSOLE)):
            try:
                await record_feature_message(self.db, channel, text, response.segments, str(receipt), origin='reminder')
            except Exception:
                log.warning('提醒已发送但记录回显消息失败: %s', channel.key(), exc_info=True)
            return "sent", receipt
        return "unknown", receipt
