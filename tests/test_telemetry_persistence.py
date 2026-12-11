"""Tests for TelemetryStore persistence round-trips and pruning."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine

from free_router.core.telemetry import Observation, Outcome
from free_router.migrations import run_migrations
from free_router.telemetry.persistence import TelemetryStore


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    p = tmp_path / "telemetry_test.db"
    run_migrations(p)
    return p


@pytest_asyncio.fixture()
async def store(db_path: Path) -> TelemetryStore:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
    yield TelemetryStore(engine, retention_days=30, max_observations=10_000)
    await engine.dispose()


def _obs(
    provider: str = "google",
    model_id: str = "m1",
    outcome: Outcome = Outcome.SUCCESS,
    latency_ms: float = 100.0,
    recorded_at: datetime | None = None,
) -> Observation:
    return Observation(
        provider=provider,
        model_id=model_id,
        outcome=outcome,
        latency_ms=latency_ms,
        recorded_at=recorded_at or datetime.now(UTC),
    )


class TestRecordObservation:
    @pytest.mark.asyncio
    async def test_record_and_query(self, store: TelemetryStore) -> None:
        obs = _obs(latency_ms=250.0, outcome=Outcome.SUCCESS)
        await store.record_observation(obs)


class TestUpsertAggregate:
    @pytest.mark.asyncio
    async def test_insert_and_update(self, store: TelemetryStore) -> None:
        row1 = {
            "provider": "google",
            "model_id": "m1",
            "latency_ms": 100.0,
            "ttfb_ms": 50.0,
            "success_rate": 1.0,
            "tool_success_rate": 1.0,
            "quota_error_ratio": 0.05,
            "latency_samples": 1,
            "outcome_samples": 1,
            "tool_samples": 1,
            "quota_samples": 1,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        await store.upsert_aggregate(row1)
        rows = await store.load_aggregates()
        assert len(rows) == 1
        assert rows[0]["provider"] == "google"
        assert rows[0]["latency_ms"] == pytest.approx(100.0)

        # Update
        row1["latency_ms"] = 120.0
        row1["latency_samples"] = 2
        await store.upsert_aggregate(row1)
        rows = await store.load_aggregates()
        assert len(rows) == 1
        assert rows[0]["latency_ms"] == pytest.approx(120.0)
        assert rows[0]["latency_samples"] == 2


class TestWriteObservation:
    @pytest.mark.asyncio
    async def test_observation_and_aggregate_are_written_together(
        self, store: TelemetryStore
    ) -> None:
        row = {
            "provider": "google",
            "model_id": "m1",
            "latency_ms": 100.0,
            "ttfb_ms": None,
            "success_rate": 1.0,
            "tool_success_rate": None,
            "quota_error_ratio": None,
            "latency_samples": 1,
            "outcome_samples": 1,
            "tool_samples": 0,
            "quota_samples": 0,
            "latency_updated_at": datetime.now(UTC).isoformat(),
            "ttfb_updated_at": None,
            "outcome_updated_at": datetime.now(UTC).isoformat(),
            "tool_updated_at": None,
            "quota_updated_at": None,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        await store.write_observation(_obs(), row)

        aggregates = await store.load_aggregates()
        assert len(aggregates) == 1
        assert aggregates[0]["outcome_samples"] == 1
        # The observation row is readable and paired with the aggregate.
        engine = store._engine  # noqa: SLF001 - verifies the persisted side of the contract
        from sqlalchemy import text

        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT COUNT(*) FROM telemetry_observations"))
            count = result.scalar()
        assert count == 1

    @pytest.mark.asyncio
    async def test_restored_aggregate_keeps_per_metric_timestamps(
        self, store: TelemetryStore
    ) -> None:
        from free_router.core.telemetry import EstimateState

        state = EstimateState()
        t0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
        state.latency_ms = 120.0
        state.latency_updated_at = t0
        state.success_rate = 0.9
        state.outcome_updated_at = t0 + timedelta(minutes=3)
        state.updated_at = t0 + timedelta(minutes=3)

        await store.write_observation(_obs(), state.to_aggregate_row("google", "m1"))
        rows = await store.load_aggregates()
        restored = EstimateState.from_aggregate_row(rows[0])

        assert restored.latency_updated_at == t0
        assert restored.outcome_updated_at == t0 + timedelta(minutes=3)


class TestPruneObservations:
    @pytest.mark.asyncio
    async def test_pruning_preserves_aggregates(self, store: TelemetryStore) -> None:
        old_ts = datetime.now(UTC) - timedelta(days=35)
        await store.record_observation(_obs(recorded_at=old_ts))
        await store.write_observation(
            _obs(),
            {
                "provider": "google",
                "model_id": "m1",
                "latency_ms": 100.0,
                "ttfb_ms": None,
                "success_rate": 1.0,
                "tool_success_rate": None,
                "quota_error_ratio": None,
                "latency_samples": 1,
                "outcome_samples": 1,
                "tool_samples": 0,
                "quota_samples": 0,
                "latency_updated_at": datetime.now(UTC).isoformat(),
                "ttfb_updated_at": None,
                "outcome_updated_at": datetime.now(UTC).isoformat(),
                "tool_updated_at": None,
                "quota_updated_at": None,
                "updated_at": datetime.now(UTC).isoformat(),
            },
        )

        deleted = await store.prune_observations()

        assert deleted == 1
        assert len(await store.load_aggregates()) == 1

    @pytest.mark.asyncio
    async def test_age_based_pruning(self, store: TelemetryStore) -> None:
        old_ts = datetime.now(UTC) - timedelta(days=35)
        await store.record_observation(_obs(recorded_at=old_ts))
        await store.record_observation(_obs())
        deleted = await store.prune_observations()
        assert deleted == 1

    @pytest.mark.asyncio
    async def test_count_based_pruning(self, tmp_path: Path) -> None:
        db_path = tmp_path / "count_test.db"
        run_migrations(db_path)
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
        small_store = TelemetryStore(engine, retention_days=365, max_observations=3)
        try:
            for _ in range(5):
                await small_store.record_observation(_obs())
            deleted = await small_store.prune_observations()
            assert deleted == 2
        finally:
            await engine.dispose()
