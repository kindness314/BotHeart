"""Local calendar times in the configured application timezone."""
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from botheart.config import settings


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
