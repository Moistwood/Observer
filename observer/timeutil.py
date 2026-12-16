"""时间工具：库里统一存 UTC，展示/按天聚合时换算到配置时区。"""
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from .config import get_settings


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_utc(dt: datetime | None) -> datetime | None:
    """SQLite 读回来的时间可能不带 tzinfo，这里按 UTC 补齐。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def get_display_tz() -> ZoneInfo:
    return ZoneInfo(get_settings().display_tz)


def to_local(dt: datetime | None) -> datetime | None:
    dt = ensure_utc(dt)
    if dt is None:
        return None
    return dt.astimezone(get_display_tz())


def local_day(dt: datetime):
    local = to_local(dt)
    return local.date() if local is not None else None
