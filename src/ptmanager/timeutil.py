from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def now_text(tz_name: str) -> str:
    return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M:%S")


def today_text(tz_name: str) -> str:
    return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")


def days_ago_text(tz_name: str, days: int) -> str:
    target = datetime.now(ZoneInfo(tz_name)) - timedelta(days=max(0, days))
    return target.strftime("%Y-%m-%d")


def age_seconds(value: str, tz_name: str) -> float:
    then = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo(tz_name))
    return (datetime.now(ZoneInfo(tz_name)) - then).total_seconds()
