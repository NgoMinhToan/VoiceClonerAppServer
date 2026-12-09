"""Time helpers shared by quotas, stats and API serialization.

The database stores naive UTC timestamps (``TIMESTAMP WITHOUT TIME ZONE``).
Anything that leaves the gateway must carry an explicit offset, otherwise a
browser parses it as local time and shifts it by the viewer's UTC offset.

Daily quotas, per-day usage rows and "today" counters all reset at midnight
in ``BUSINESS_TIMEZONE`` (default ``Asia/Ho_Chi_Minh``), not at UTC midnight.
"""

import os
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Optional
from zoneinfo import ZoneInfo

BUSINESS_TIMEZONE = os.getenv("BUSINESS_TIMEZONE", "Asia/Ho_Chi_Minh")


def business_tz() -> tzinfo:
    try:
        return ZoneInfo(BUSINESS_TIMEZONE)
    except Exception:
        return timezone(timedelta(hours=7))


def business_today(now: Optional[datetime] = None) -> date:
    """Current calendar date in the business timezone."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(business_tz()).date()


def business_day_start_utc(now: Optional[datetime] = None) -> datetime:
    """Midnight of the current business day, as naive UTC for DB comparisons."""
    today = business_today(now)
    local_midnight = datetime(today.year, today.month, today.day, tzinfo=business_tz())
    return local_midnight.astimezone(timezone.utc).replace(tzinfo=None)


def iso_utc(value: Optional[datetime]) -> Optional[str]:
    """Serialize a datetime as ISO 8601 with an explicit offset.

    Naive values are the gateway's stored UTC timestamps, so they are tagged
    as UTC rather than guessed as local time.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
