"""Local calendar times in the configured application timezone."""
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from botheart.config import settings

WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


def local_tz() -> tzinfo:
    name = settings.timezone
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name != 'Asia/Shanghai':
            raise
        return timezone(timedelta(hours=8), name)


def now_local() -> datetime:
    return datetime.now(local_tz())


def from_ts(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, local_tz())


def to_ts(local_dt: datetime) -> float:
    if local_dt.tzinfo is None:
        local_dt = local_dt.replace(tzinfo=local_tz())
    return local_dt.timestamp()


def day_period(hour: int) -> str:
    if hour < 5:
        return "凌晨"
    if hour < 8:
        return "清晨"
    if hour < 12:
        return "上午"
    if hour < 14:
        return "中午"
    if hour < 18:
        return "下午"
    if hour < 20:
        return "傍晚"
    return "晚上"


def weekday_cn(dt: datetime, *, short: bool = False) -> str:
    prefix = "周" if short else "星期"
    return f"{prefix}{WEEKDAYS[dt.weekday()]}"


def relative_time_cn(ts: float, now_dt: datetime | None = None) -> str:
    """将时间戳转为直观中文相对时间（含今天/昨天/前天语义，避免模型心算日期出错）。"""
    if not ts or ts <= 0:
        return "时间未知"
    now = now_dt if now_dt is not None else now_local()
    if now.tzinfo is None:
        now = now.replace(tzinfo=local_tz())
    dt = from_ts(ts)
    delta_s = now.timestamp() - ts
    if delta_s < -60:
        return "即将"
    if delta_s < 90:
        return "刚刚"
    delta_days = (now.date() - dt.date()).days
    if delta_days == 0:
        mins = max(1, int(delta_s // 60))
        if mins < 60:
            return f"今天·{mins}分钟前"
        hours = mins // 60
        rem = mins % 60
        return f"今天·{hours}小时前" if rem < 10 else f"今天·{hours}小时{rem}分钟前"
    if delta_days == 1:
        return "昨天"
    if delta_days == 2:
        return "前天"
    if 3 <= delta_days <= 30:
        return f"{delta_days}天前"
    if delta_days > 30:
        months = max(1, delta_days // 30)
        return f"约{months}个月前"
    return dt.strftime("%Y-%m-%d")


def format_current_time_block(
    now_dt: datetime | None = None,
    *,
    last_msg_ts: float | None = None,
) -> str:
    """生成清晰无歧义的当前时间锚点块（含 ISO、星期、时段、昨今明日历对照与距上次对话间隔）。"""
    now = now_dt if now_dt is not None else now_local()
    if now.tzinfo is None:
        now = now.replace(tzinfo=local_tz())
    yesterday = now - timedelta(days=1)
    tomorrow = now + timedelta(days=1)
    lines = [
        f"{now.isoformat(timespec='minutes')} {weekday_cn(now)}（{day_period(now.hour)}）",
        (
            f"日历锚点：昨天={yesterday.strftime('%Y-%m-%d')}（{weekday_cn(yesterday)}），"
            f"今天={now.strftime('%Y-%m-%d')}（{weekday_cn(now)}），"
            f"明天={tomorrow.strftime('%Y-%m-%d')}（{weekday_cn(tomorrow)}）"
        ),
    ]
    if last_msg_ts and last_msg_ts > 0:
        delta_s = now.timestamp() - last_msg_ts
        if delta_s >= 0:
            prev_dt = from_ts(last_msg_ts)
            delta_days = (now.date() - prev_dt.date()).days
            mins = int(delta_s // 60)
            if mins < 2:
                gap = "不到 2 分钟（紧接着聊）"
            elif mins < 60:
                gap = f"{mins} 分钟"
            elif mins < 24 * 60:
                h, m = divmod(mins, 60)
                gap = f"{h} 小时" if m < 5 else f"{h} 小时 {m} 分钟"
            else:
                days = max(1, delta_days)
                gap = f"约 {days} 天"
            if delta_days == 0:
                lines.append(f"距本会话上一条消息：{gap}（同一天）")
            else:
                prev_rel = relative_time_cn(last_msg_ts, now)
                lines.append(
                    f"距本会话上一条消息：{gap}（已跨天，上一条在 {prev_rel} {prev_dt.strftime('%H:%M')}）"
                )
    return "\n".join(lines)


def format_history_time_cn(ts: float, now_dt: datetime | None = None) -> str:
    dt = from_ts(ts)
    rel = relative_time_cn(ts, now_dt)
    return f"{dt.isoformat(timespec='minutes')} ({weekday_cn(dt, short=True)}·{rel})"


def format_memory_time_cn(ts: float, now_dt: datetime | None = None) -> str:
    dt = from_ts(ts)
    rel = relative_time_cn(ts, now_dt)
    return f"{dt.strftime('%Y-%m-%d %H:%M')} ({rel})"


def format_readable_ts(ts: float) -> str:
    dt = from_ts(ts)
    return f"{dt.strftime('%Y-%m-%d %H:%M')} {weekday_cn(dt, short=True)}"
