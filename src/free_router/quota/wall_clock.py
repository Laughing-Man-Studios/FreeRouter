"""DST-safe wall-clock daily quota bucket helpers (M7, ADR-0019).

Uses stdlib :mod:`zoneinfo` (backed by ``tzdata`` in slim container images) to
compute exact half-open local calendar buckets ``[start, end)`` in UTC epoch
seconds. Spring-forward days span 23 hours; fall-back days span 25 hours.
Nonexistent local target times advance to the first valid instant, and ambiguous
local target times select the earlier occurrence (``fold=0``) deterministically.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "TIME_OF_DAY_PATTERN",
    "local_day_boundary_utc",
    "next_wall_clock_reset",
    "parse_time_of_day",
    "validate_timezone",
    "wall_clock_bucket",
]

TIME_OF_DAY_PATTERN = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def validate_timezone(tz_name: str) -> ZoneInfo:
    """Validate and return an IANA :class:`ZoneInfo` timezone."""
    if not isinstance(tz_name, str) or not tz_name.strip():
        raise ValueError("reset_timezone must be a non-empty IANA timezone name.")
    cleaned = tz_name.strip()
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"Unknown IANA timezone '{cleaned}'.") from exc


def parse_time_of_day(value: str) -> tuple[int, int]:
    """Validate ``HH:MM`` (24-hour) and return ``(hour, minute)``."""
    if not isinstance(value, str) or not TIME_OF_DAY_PATTERN.fullmatch(value):
        raise ValueError(f"reset_time_of_day must be 24-hour 'HH:MM', got {value!r}.")
    hour_str, minute_str = value.split(":", 1)
    return int(hour_str), int(minute_str)


def local_day_boundary_utc(
    local_date: date,
    hour: int,
    minute: int,
    tz: ZoneInfo,
) -> datetime:
    """Convert a local calendar target date and time to an exact UTC instant.

    - Ambiguous local times (fall-back DST): ``fold=0`` selects the earlier
      occurrence deterministically.
    - Nonexistent local times (spring-forward DST gap): advances to the first
      valid local instant immediately following the gap.
    """
    naive = datetime(local_date.year, local_date.month, local_date.day, hour, minute)
    candidate = naive.replace(tzinfo=tz, fold=0)
    utc_dt = candidate.astimezone(UTC)
    round_trip = utc_dt.astimezone(tz)
    if round_trip.replace(tzinfo=None) != naive:
        # Nonexistent local time inside a DST spring-forward gap.
        # Compute the UTC instant using the *post-transition* offset (fold=1)
        # only if that falls after the gap; otherwise step back from the gap
        # exit to locate the exact first valid instant.
        probe_after = (naive + timedelta(hours=3)).replace(tzinfo=tz, fold=1).astimezone(UTC)
        probe_before = (naive - timedelta(hours=3)).replace(tzinfo=tz, fold=0).astimezone(UTC)
        offset_after = probe_after.astimezone(tz).utcoffset()
        offset_before = probe_before.astimezone(tz).utcoffset()
        if offset_after is not None and offset_before is not None:
            # The transition happened between probe_before and probe_after.
            # Find the earliest UTC minute whose local offset equals offset_after.
            lo = int(probe_before.timestamp()) // 60
            hi = int(probe_after.timestamp()) // 60
            while lo < hi:
                mid = (lo + hi) // 2
                mid_dt = datetime.fromtimestamp(mid * 60, tz=UTC).astimezone(tz)
                if mid_dt.utcoffset() == offset_after:
                    hi = mid
                else:
                    lo = mid + 1
            return datetime.fromtimestamp(lo * 60, tz=UTC)
    return utc_dt


def wall_clock_bucket(
    now_utc_ts: float,
    tz_name: str,
    time_of_day: str,
) -> tuple[float, float]:
    """Return the half-open UTC epoch bucket ``(start, end)`` containing ``now_utc_ts``."""
    tz = validate_timezone(tz_name)
    hour, minute = parse_time_of_day(time_of_day)
    now_utc = datetime.fromtimestamp(now_utc_ts, tz=UTC)
    local_date = now_utc.astimezone(tz).date()

    boundary_today = local_day_boundary_utc(local_date, hour, minute, tz)
    if now_utc < boundary_today:
        start = local_day_boundary_utc(local_date - timedelta(days=1), hour, minute, tz)
        end = boundary_today
    else:
        start = boundary_today
        end = local_day_boundary_utc(local_date + timedelta(days=1), hour, minute, tz)
    return start.timestamp(), end.timestamp()


def next_wall_clock_reset(
    now_utc: datetime,
    tz_name: str,
    time_of_day: str,
) -> datetime:
    """Return the next UTC wall-clock reset boundary strictly after ``now_utc``."""
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware.")
    _, end_ts = wall_clock_bucket(now_utc.astimezone(UTC).timestamp(), tz_name, time_of_day)
    return datetime.fromtimestamp(end_ts, tz=UTC)
