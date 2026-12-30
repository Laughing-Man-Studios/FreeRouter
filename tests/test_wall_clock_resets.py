"""Tests for config-driven wall-clock daily quota resets and DST safety (T166)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from free_router.quota.dimensions import (
    SECONDS_PER_DAY,
    DimensionResource,
    Provenance,
    QuotaDimension,
    WindowReset,
)
from free_router.quota.tracker import QuotaTracker
from free_router.quota.wall_clock import wall_clock_bucket


def _daily_la_dim(limit: float = 2.0, time_of_day: str | None = "00:00") -> QuotaDimension:
    return QuotaDimension(
        resource=DimensionResource.REQUESTS,
        limit=limit,
        window_seconds=SECONDS_PER_DAY,
        reset=WindowReset.FIXED,
        provenance=Provenance.MEASURED,
        reset_timezone="America/Los_Angeles",
        reset_time_of_day=time_of_day,
    )


def test_wall_clock_field_validation_rules() -> None:
    # Default time_of_day when timezone set.
    dim = _daily_la_dim(time_of_day=None)
    assert dim.reset_time_of_day == "00:00"
    assert dim.is_wall_clock_fixed is True

    # Rejected on ROLLING.
    with pytest.raises(ValidationError, match="reset='fixed'"):
        QuotaDimension(
            resource=DimensionResource.REQUESTS,
            limit=10,
            window_seconds=SECONDS_PER_DAY,
            reset=WindowReset.ROLLING,
            provenance=Provenance.PLACEHOLDER,
            reset_timezone="UTC",
        )

    # Rejected on non-86400 FIXED.
    with pytest.raises(ValidationError, match="86400"):
        QuotaDimension(
            resource=DimensionResource.REQUESTS,
            limit=10,
            window_seconds=3600,
            reset=WindowReset.FIXED,
            provenance=Provenance.PLACEHOLDER,
            reset_timezone="UTC",
        )

    # Rejected when time_of_day without timezone.
    with pytest.raises(ValidationError, match="reset_timezone"):
        QuotaDimension(
            resource=DimensionResource.REQUESTS,
            limit=10,
            window_seconds=SECONDS_PER_DAY,
            reset=WindowReset.FIXED,
            provenance=Provenance.PLACEHOLDER,
            reset_time_of_day="04:00",
        )

    # Rejected invalid timezone / time format.
    with pytest.raises(ValidationError, match="Unknown IANA timezone"):
        QuotaDimension(
            resource=DimensionResource.REQUESTS,
            limit=10,
            window_seconds=SECONDS_PER_DAY,
            reset=WindowReset.FIXED,
            provenance=Provenance.PLACEHOLDER,
            reset_timezone="Mars/Olympus_Mons",
        )
    with pytest.raises(ValidationError, match="HH:MM"):
        _daily_la_dim(time_of_day="25:00")


def test_dst_spring_forward_23h_and_fall_back_25h_buckets() -> None:
    # America/Los_Angeles spring-forward: 2026-03-08 (23-hour day).
    spring_midday = datetime(2026, 3, 8, 20, 0, tzinfo=UTC).timestamp()
    start, end = wall_clock_bucket(spring_midday, "America/Los_Angeles", "00:00")
    assert end - start == 23 * 3600

    # America/Los_Angeles fall-back: 2026-11-01 (25-hour day).
    fall_midday = datetime(2026, 11, 1, 20, 0, tzinfo=UTC).timestamp()
    start_fb, end_fb = wall_clock_bucket(fall_midday, "America/Los_Angeles", "00:00")
    assert end_fb - start_fb == 25 * 3600


async def test_wall_clock_reset_and_persistence_across_boundary() -> None:
    dim = _daily_la_dim(limit=1.0)
    mono = [100.0]
    # 2026-03-08 07:59 UTC is 2026-03-07 23:59 PST (just before midnight Pacific).
    before = datetime(2026, 3, 8, 7, 59, tzinfo=UTC).timestamp()
    after = datetime(2026, 3, 8, 8, 1, tzinfo=UTC).timestamp()
    wall = [before]

    tracker = QuotaTracker(
        {("google", "m1"): (dim,)},
        clock=lambda: mono[0],
        wall_clock=lambda: wall[0],
    )
    res = await tracker.reserve("google", "m1", 10)
    assert res is not None
    assert tracker.daily_requests_exhausted("google", "m1") is True
    assert tracker.available("google", "m1") is False

    exported = tracker.export_windows()
    assert len(exported) == 1
    assert exported[0]["reset_at"] == "2026-03-08T08:00:00Z"

    # Restart BEFORE midnight preserves usage.
    restored_before = QuotaTracker(
        {("google", "m1"): (dim,)},
        clock=lambda: 10.0,
        wall_clock=lambda: before + 30.0,
    )
    assert restored_before.import_windows(exported) == 1
    assert restored_before.available("google", "m1") is False

    # Restart AFTER midnight drops expired bucket.
    restored_after = QuotaTracker(
        {("google", "m1"): (dim,)},
        clock=lambda: 10.0,
        wall_clock=lambda: after,
    )
    assert restored_after.import_windows(exported) == 0
    assert restored_after.available("google", "m1") is True

    # Live tracker also resets at exact local boundary.
    wall[0] = after
    mono[0] += 120.0
    assert tracker.available("google", "m1") is True
    assert tracker.daily_requests_exhausted("google", "m1") is False


async def test_reconfigure_changes_identity_on_timezone_change() -> None:
    la = _daily_la_dim(limit=2.0)
    utc = QuotaDimension(
        resource=DimensionResource.REQUESTS,
        limit=2.0,
        window_seconds=SECONDS_PER_DAY,
        reset=WindowReset.FIXED,
        provenance=Provenance.MEASURED,
        reset_timezone="UTC",
        reset_time_of_day="00:00",
    )
    tracker = QuotaTracker(
        {("google", "m1"): (la,)},
        clock=lambda: 100.0,
        wall_clock=lambda: datetime(2026, 5, 1, 12, 0, tzinfo=UTC).timestamp(),
    )
    assert await tracker.reserve("google", "m1", 10) is not None
    assert tracker.used("google", "m1", DimensionResource.REQUESTS) == 1.0

    await tracker.reconfigure(
        {("google", "m1"): (utc,)},
        safety_margin=1.1,
        output_token_assumption=128,
    )
    assert tracker.used("google", "m1", DimensionResource.REQUESTS) == 0.0


async def test_fall_back_25h_day_prune_retains_live_bucket_entries() -> None:
    """During a 25-hour fall-back day, prune() must not drop entries >24h old inside the bucket."""
    dim = _daily_la_dim(limit=300.0)
    # 2026-11-01 07:05 UTC is 2026-11-01 00:05 PDT (start of 25-hour day).
    # 2026-11-02 07:30 UTC is 2026-11-01 23:30 PST (24h25m later, SAME local day!).
    early = datetime(2026, 11, 1, 7, 5, tzinfo=UTC).timestamp()
    late = datetime(2026, 11, 2, 7, 30, tzinfo=UTC).timestamp()
    mono = [100.0]
    wall = [early]

    tracker = QuotaTracker(
        {("google", "m1"): (dim,)},
        clock=lambda: mono[0],
        wall_clock=lambda: wall[0],
    )
    # Exceed _PRUNE_THRESHOLD (256) so prune() actually runs on reservation.
    for _ in range(258):
        assert await tracker.reserve("google", "m1", 1) is not None

    wall[0] = late
    mono[0] = 100.0 + (late - early)
    assert await tracker.reserve("google", "m1", 1) is not None
    # All 259 entries are in the same 25-hour local day bucket and must remain counted.
    assert tracker.used("google", "m1", DimensionResource.REQUESTS) == 259.0
    assert tracker.available("google", "m1") is True
    assert tracker.daily_requests_exhausted("google", "m1") is False


async def test_import_windows_discards_mismatched_reset_at() -> None:
    """Persisted usage whose reset_at does not match the current boundary is discarded."""
    la_dim = _daily_la_dim(limit=1.0)
    utc_dim = QuotaDimension(
        resource=DimensionResource.REQUESTS,
        limit=1.0,
        window_seconds=SECONDS_PER_DAY,
        reset=WindowReset.FIXED,
        provenance=Provenance.MEASURED,
        reset_timezone="UTC",
        reset_time_of_day="00:00",
    )
    now_wall = datetime(2026, 5, 1, 12, 0, tzinfo=UTC).timestamp()
    tracker = QuotaTracker(
        {("google", "m1"): (la_dim,)},
        clock=lambda: 100.0,
        wall_clock=lambda: now_wall,
    )
    assert await tracker.reserve("google", "m1", 1) is not None
    exported = tracker.export_windows()

    # Restoring LA-boundary rows under a UTC configuration must discard them.
    restored = QuotaTracker(
        {("google", "m1"): (utc_dim,)},
        clock=lambda: 10.0,
        wall_clock=lambda: now_wall,
    )
    assert restored.import_windows(exported) == 0
    assert restored.available("google", "m1") is True
