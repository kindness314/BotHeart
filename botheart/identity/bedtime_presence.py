"""QQ 早睡提醒与 Android 伴侣手机使用状态联动。

职责：
1. 接收伴侣 App 在睡前时段上报的轻量状态（仅含在用/息屏起始时间与窗口，不接收任何应用明细）。
2. 在调度器触发 QQ 固定早睡循环提醒前判定是否跳过：
   - 手机仍在亮屏使用，或刚息屏不足阈值（默认 10 分钟）→ 照常发 QQ 提醒。
   - 手机已持续息屏达阈值 → 跳过本次并记录当晚周期已入睡，停掉当晚后续固定早睡提醒（明晚照常）。
   - 当晚若中途重新亮屏使用 → 立即清除当晚入睡标记，恢复后续固定早睡提醒。
   - 若超过 30 分钟未收到上报且当晚未确认入睡（如断网/后台被杀）→ 保守照常发送，防漏提醒。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta

from botheart.core.clock import from_ts

DEFAULT_BEDTIME_START_MIN = 23 * 60 + 30  # 23:30
DEFAULT_BEDTIME_END_MIN = 6 * 60          # 06:00
DEFAULT_SUPPRESS_AFTER_SEC = 600          # 10 分钟
STALE_REPORT_SECONDS = 30 * 60            # 30 分钟未上报且未确认入睡则保守照常提醒
MAX_ASLEEP_CONTINUITY_SECONDS = 8 * 3600  # 同一睡眠周期内最长允许 Doze 延续 8 小时
_PRE_WINDOW_GRACE_MIN = 15                # 允许窗口开始前 15 分钟内的早睡提醒也命中联动

_KV_PREFIX = "companion:bedtime_presence:"

_BEDTIME_CONTENT_RE = re.compile(
    r"早睡|睡了|还没睡|该睡|睡觉|睡前|去睡|快睡|躺下|关灯|"
    r"放下手机|手机放下|手机放下去|手机扣|别熬夜|熬夜|休息了|该休息|bedtime|sleep",
    re.IGNORECASE,
)


def presence_key(channel_key: str) -> str:
    return f"{_KV_PREFIX}{channel_key}"


def _parse_hhmm(time_of_day: str) -> int | None:
    text = (time_of_day or "").strip()
    if len(text) != 5 or text[2] != ":":
        return None
    try:
        hour = int(text[:2])
        minute = int(text[3:])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _in_window(minute_of_day: int, start_min: int, end_min: int, *, grace_before: int = 0) -> bool:
    if start_min == end_min:
        return False
    effective_start = (start_min - grace_before) % 1440
    if effective_start < end_min:
        return effective_start <= minute_of_day < end_min
    return minute_of_day >= effective_start or minute_of_day < end_min


def cycle_for_moment(dt: datetime, start_min: int, end_min: int, *, grace_before: int = _PRE_WINDOW_GRACE_MIN) -> str | None:
    """返回当前时刻所属的睡眠周期日期（YYYY-MM-DD，以入睡窗口开始日为准）；不在窗口返回 None。"""
    minute_of_day = dt.hour * 60 + dt.minute
    if not _in_window(minute_of_day, start_min, end_min, grace_before=grace_before):
        return None
    effective_start = (start_min - grace_before) % 1440
    overnight = effective_start > end_min
    if overnight and minute_of_day < end_min:
        return (dt.date() - timedelta(days=1)).isoformat()
    return dt.date().isoformat()


def is_bedtime_reminder(row: dict, start_min: int = DEFAULT_BEDTIME_START_MIN, end_min: int = DEFAULT_BEDTIME_END_MIN) -> bool:
    """仅匹配手动创建的固定循环/每日早睡提醒，避免误伤课程、考试或其他深夜事务提醒。"""
    if row.get("origin"):
        return False
    if row.get("kind") not in ("recurring", "daily"):
        return False
    minute_of_day = _parse_hhmm(row.get("time_of_day", ""))
    if minute_of_day is None:
        return False
    if not _in_window(minute_of_day, start_min, end_min, grace_before=_PRE_WINDOW_GRACE_MIN):
        return False
    return bool(_BEDTIME_CONTENT_RE.search(row.get("content") or ""))


async def read_bedtime_presence(db, channel_key: str) -> dict | None:
    raw = await db.kv_get(presence_key(channel_key))
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


async def record_bedtime_presence(
    db,
    channel_key: str,
    *,
    enabled: bool,
    in_use: bool,
    screen_off_since: float | None = None,
    bedtime_start_min: int = DEFAULT_BEDTIME_START_MIN,
    bedtime_end_min: int = DEFAULT_BEDTIME_END_MIN,
    suppress_after_sec: int = DEFAULT_SUPPRESS_AFTER_SEC,
    manual_sleep: bool = False,
    manual_wake: bool = False,
    now: float | None = None,
) -> dict:
    """保存伴侣 App 上报的早睡在用状态，按周期维护手动入睡（#33）与自动息屏确认。"""
    ts = float(time.time() if now is None else now)
    start_min = int(bedtime_start_min) % 1440
    end_min = int(bedtime_end_min) % 1440
    threshold = max(60, min(3600, int(suppress_after_sec)))
    dt = from_ts(ts)
    cycle = cycle_for_moment(dt, start_min, end_min)
    manual_window_cycle = cycle or cycle_for_moment(dt, start_min, end_min, grace_before=90)

    async with db.transaction():
        prior = await read_bedtime_presence(db, channel_key) or {}
        clean_off_since: float | None = None
        asleep_cycle: str | None = None
        prior_manual = prior.get("manual_sleep_cycle")
        manual_sleep_cycle: str | None = (
            prior_manual if (manual_window_cycle is not None and prior_manual == manual_window_cycle) else None
        )

        if not enabled or manual_wake:
            asleep_cycle = None
            manual_sleep_cycle = None
        elif manual_sleep:
            # 显式手动「我准备睡了」：放宽至睡前窗口前 90 分钟（如 22:00 起即可报早睡），但白昼窗口外仍不伪造时间戳（R4-04）
            if manual_window_cycle is not None:
                clean_off_since = ts
                manual_sleep_cycle = manual_window_cycle
                asleep_cycle = manual_window_cycle
            else:
                clean_off_since = None
        elif in_use:
            clean_off_since = None
            if manual_sleep_cycle is not None:
                # 当晚已显式报入睡：保留当晚静默，直到次日周期自然过期或用户显式点「我醒了」
                asleep_cycle = manual_sleep_cycle
            else:
                asleep_cycle = None
        else:
            if screen_off_since is not None and (ts - 16 * 3600) <= float(screen_off_since) <= ts + 60:
                clean_off_since = min(float(screen_off_since), ts)
            elif not prior.get("in_use") and isinstance(prior.get("screen_off_since"), (int, float)):
                prev_off = float(prior["screen_off_since"])
                if (ts - 16 * 3600) <= prev_off <= ts:
                    clean_off_since = prev_off
            else:
                clean_off_since = ts

            if cycle is not None:
                if manual_sleep_cycle == cycle or prior.get("asleep_cycle") == cycle:
                    asleep_cycle = cycle
                elif clean_off_since is not None and (ts - clean_off_since) >= threshold:
                    asleep_cycle = cycle
            elif manual_sleep_cycle is not None:
                asleep_cycle = manual_sleep_cycle

        state = {
            "enabled": bool(enabled),
            "in_use": bool(in_use),
            "screen_off_since": clean_off_since,
            "bedtime_start_min": start_min,
            "bedtime_end_min": end_min,
            "suppress_after_sec": threshold,
            "reported_at": ts,
            "asleep_cycle": asleep_cycle,
            "manual_sleep_cycle": manual_sleep_cycle,
        }
        await db.kv_set(presence_key(channel_key), json.dumps(state, ensure_ascii=False))
        return state


async def should_suppress_bedtime_reminder(
    db,
    channel_key: str,
    row: dict,
    now: float | None = None,
) -> tuple[bool, str]:
    """判定当前到点的提醒是否应因「手机已放下」而跳过。返回 (是否跳过, 原因)。"""
    ts = float(time.time() if now is None else now)
    data = await read_bedtime_presence(db, channel_key)
    if not data or not data.get("enabled", True):
        return False, "linkage_disabled_or_absent"

    start_min = int(data.get("bedtime_start_min", DEFAULT_BEDTIME_START_MIN)) % 1440
    end_min = int(data.get("bedtime_end_min", DEFAULT_BEDTIME_END_MIN)) % 1440
    if not is_bedtime_reminder(row, start_min, end_min):
        return False, "not_bedtime_reminder"

    reminder_cycle = cycle_for_moment(from_ts(ts), start_min, end_min)
    if reminder_cycle is None:
        return False, "outside_bedtime_window"

    # #33: 当晚显式手动报入睡优先于短暂亮屏状态，次日周期自然失效
    if data.get("manual_sleep_cycle") == reminder_cycle:
        return True, "manual_sleep_confirmed"

    if data.get("in_use", True):
        return False, "phone_in_use"

    reported_at = float(data.get("reported_at") or 0.0)
    age = ts - reported_at
    if age < -60:
        return False, "invalid_report_clock"

    threshold = max(60, int(data.get("suppress_after_sec", DEFAULT_SUPPRESS_AFTER_SEC)))
    off_since = data.get("screen_off_since")
    idle_sec = (ts - float(off_since)) if isinstance(off_since, (int, float)) and float(off_since) <= ts else 0.0

    if age <= STALE_REPORT_SECONDS:
        if idle_sec >= threshold:
            if data.get("asleep_cycle") != reminder_cycle:
                data["asleep_cycle"] = reminder_cycle
                await db.kv_set(presence_key(channel_key), json.dumps(data, ensure_ascii=False))
            return True, "phone_idle_confirmed"
        return False, "idle_below_threshold"

    # 超过 30 分钟未上报：仅当本睡眠周期内已确认息屏入睡且未超 8 小时延续上限时继续抑制（应对深度 Doze）；
    # 否则保守照常发 QQ 提醒（防断网或后台被杀漏提醒）。
    if data.get("asleep_cycle") == reminder_cycle and age <= MAX_ASLEEP_CONTINUITY_SECONDS:
        return True, "same_night_asleep_continuity"
    return False, "stale_report_conservative_send"
