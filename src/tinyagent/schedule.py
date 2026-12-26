"""Turning a schedule description into the next run time."""

from __future__ import annotations

import time
from datetime import datetime
from zoneinfo import ZoneInfo

from croniter import croniter


def next_cron(cron: str, tz: ZoneInfo, after: float | None = None) -> float:
    base = datetime.fromtimestamp(after if after is not None else time.time(), tz)
    return croniter(cron, base).get_next(datetime).timestamp()


def first_run(tz: ZoneInfo, cron: str = "", at: str = "", in_minutes: float | None = None) -> float:
    """Exactly one of cron / at / in_minutes must be given. Raises ValueError."""
    given = [bool(cron), bool(at), in_minutes is not None]
    if sum(given) != 1:
        raise ValueError("give exactly one of: cron, at, in_minutes")
    if cron:
        if len(cron.split()) != 5 or not croniter.is_valid(cron):
            raise ValueError(f"invalid 5-field cron expression: {cron!r}")
        return next_cron(cron, tz)
    if in_minutes is not None:
        if in_minutes <= 0:
            raise ValueError("in_minutes must be positive")
        return time.time() + in_minutes * 60
    try:
        when = datetime.fromisoformat(at)
    except ValueError:
        raise ValueError(f"invalid ISO datetime: {at!r} (expected e.g. 2027-01-31T09:00)") from None
    if when.tzinfo is None:
        when = when.replace(tzinfo=tz)
    if when.timestamp() <= time.time():
        raise ValueError(f"{at} is in the past")
    return when.timestamp()


def fmt_time(ts: float | None, tz: ZoneInfo) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M %Z")
