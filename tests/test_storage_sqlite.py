"""SQLite transaction rollback, health check, and error-diagnostic tests (Issue #30)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine

from free_router.core.telemetry import Observation, Outcome
from free_router.db.engine import init_db_engine
from free_router.migrations import head_revision
from free_router.storage import (
    AuditEventInput,
    AuditOutcome,
    ManagedResourceType,
    RevisionConflictError,
    StorageUnavailableError,
)
from free_router.storage.sqlite import SqliteStorageBackend


@pytest_asyncio.fixture()
async def backend(tmp_path: Path) -> SqliteStorageBackend:
    engine = await init_db_engine(tmp_path / "router.db")
    try:
        yield SqliteStorageBackend(engine)
    finally:
        await engine.dispose()


async def test_transaction_commits_multi_aggregate_write_atomically(
    backend: SqliteStorageBackend,
) -> None:
    """Config mutation and audit event commit together in one transaction."""
    async with backend.transaction() as tx:
        record = await tx.configs.upsert(
            resource_type=ManagedResourceType.QUOTA_POLICY,
            resource_key="global",
            value={"estimation_safety_margin": 1.2},
            expected_revision=0,
        )
        await tx.audit.append(
            AuditEventInput(
                occurred_at=datetime.now(UTC),
                actor="operator",
                action="config.update",
                resource_type="quota_policy",
                resource_id="global",
                outcome=AuditOutcome.SUCCESS,
                correlation_id="corr-1",
                revision=record.revision,
                changed_fields=("estimation_safety_margin",),
            )
        )

    assert await backend.configs.current_revision() == 1
    assert await backend.configs.get(ManagedResourceType.QUOTA_POLICY, "global") is not None
    assert await backend.audit.count_events() == 1


_AGGREGATE_ROW = {
    "provider": "google",
    "model_id": "gemini-2.5-flash",
    "latency_ms": 120.0,
    "ttfb_ms": None,
    "success_rate": 1.0,
    "tool_success_rate": None,
    "quota_error_ratio": None,
    "latency_samples": 1,
    "outcome_samples": 1,
    "tool_samples": 0,
    "quota_samples": 0,
    "latency_updated_at": "2026-12-16T00:00:00+00:00",
    "ttfb_updated_at": None,
    "outcome_updated_at": "2026-12-16T00:00:00+00:00",
    "tool_updated_at": None,
    "quota_updated_at": None,
    "updated_at": "2026-12-16T00:00:00+00:00",
}


async def test_transaction_rolls_back_metrics_writes_with_config(
    backend: SqliteStorageBackend,
) -> None:
    """Metrics writes share the unit-of-work connection and roll back with it."""
    obs = Observation(provider="google", model_id="gemini-2.5-flash", outcome=Outcome.SUCCESS)

    with pytest.raises(RuntimeError):
        async with backend.transaction() as tx:
            await tx.configs.upsert(
                resource_type=ManagedResourceType.QUOTA_POLICY,
                resource_key="global",
                value={"estimation_safety_margin": 1.2},
                expected_revision=0,
            )
            await tx.metrics.write_observation(obs, _AGGREGATE_ROW)
            await tx.metrics.upsert_aggregate(_AGGREGATE_ROW)
            raise RuntimeError("rollback after mixed writes")

    assert await backend.configs.current_revision() == 0
    assert await backend.metrics.load_aggregates() == []
    summary = await backend.metrics.summarize_observations()
    assert summary.total_requests == 0


async def test_transaction_commits_config_and_metrics_together(
    backend: SqliteStorageBackend,
) -> None:
    """A config write followed by a metrics write in one UoW does not lock or diverge."""
    obs = Observation(provider="google", model_id="gemini-2.5-flash", outcome=Outcome.SUCCESS)

    async with backend.transaction() as tx:
        await tx.configs.upsert(
            resource_type=ManagedResourceType.QUOTA_POLICY,
            resource_key="global",
            value={"estimation_safety_margin": 1.2},
            expected_revision=0,
        )
        await tx.metrics.write_observation(obs, _AGGREGATE_ROW)

    assert await backend.configs.current_revision() == 1
    assert len(await backend.metrics.load_aggregates()) == 1
    summary = await backend.metrics.summarize_observations()
    assert summary.total_requests == 1


async def test_transaction_rolls_back_quota_writes_with_config(
    backend: SqliteStorageBackend,
) -> None:
    """Quota writes share the unit-of-work connection and roll back with it."""
    window_row = {
        "provider": "google",
        "model_id": "gemini-2.5-flash",
        "resource": "requests_per_minute",
        "window_seconds": 60.0,
        "reset_kind": "rolling",
        "reset_at": None,
        "entries": [],
        "flushed_at": "2026-12-16T00:00:00+00:00",
    }

    with pytest.raises(RuntimeError):
        async with backend.transaction() as tx:
            await tx.configs.upsert(
                resource_type=ManagedResourceType.QUOTA_POLICY,
                resource_key="global",
                value={"estimation_safety_margin": 1.2},
                expected_revision=0,
            )
            await tx.quotas.save_windows([window_row])
            raise RuntimeError("rollback after quota write")

    assert await backend.configs.current_revision() == 0
    assert await backend.quotas.load_windows() == []


async def test_unexpected_adapter_errors_are_not_translated(
    backend: SqliteStorageBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Programming errors propagate instead of becoming storage_unavailable."""

    async def boom(*args: object, **kwargs: object) -> None:
        raise KeyError("adapter bug")

    monkeypatch.setattr("free_router.telemetry.persistence.TelemetryStore.upsert_aggregate", boom)
    with pytest.raises(KeyError, match="adapter bug"):
        await backend.metrics.upsert_aggregate(_AGGREGATE_ROW)


async def test_transaction_rolls_back_all_writes_on_audit_failure(
    backend: SqliteStorageBackend,
) -> None:
    """If the audit write fails, the config mutation and revision bump are rolled back."""

    class _Boom(RuntimeError):
        pass

    with pytest.raises(_Boom):
        async with backend.transaction() as tx:
            await tx.configs.upsert(
                resource_type=ManagedResourceType.ROUTING_POLICY,
                resource_key="default",
                value={"latency_ceiling_ms": 2500},
                expected_revision=0,
            )
            raise _Boom("simulated audit failure")

    assert await backend.configs.current_revision() == 0
    assert await backend.configs.get(ManagedResourceType.ROUTING_POLICY, "default") is None
    assert await backend.audit.count_events() == 0


async def test_transaction_rolls_back_earlier_writes_on_revision_conflict(
    backend: SqliteStorageBackend,
) -> None:
    """A RevisionConflictError mid-transaction rolls back earlier writes in the same UoW."""
    with pytest.raises(RevisionConflictError):
        async with backend.transaction() as tx:
            await tx.audit.append(
                AuditEventInput(
                    occurred_at=datetime.now(UTC),
                    actor="operator",
                    action="config.update",
                    resource_type="routing_policy",
                    resource_id="default",
                    outcome=AuditOutcome.REJECTED,
                    correlation_id="corr-conflict",
                )
            )
            await tx.configs.upsert(
                resource_type=ManagedResourceType.ROUTING_POLICY,
                resource_key="default",
                value={"latency_ceiling_ms": 2500},
                expected_revision=999,
            )

    assert await backend.audit.count_events() == 0
    assert await backend.configs.current_revision() == 0


async def test_health_check_reports_healthy_wal_and_revision(
    backend: SqliteStorageBackend,
) -> None:
    """Healthy SQLite backend reports WAL mode and current Alembic head revision."""
    health = await backend.health_check()

    assert health.backend == "sqlite"
    assert health.healthy is True
    assert health.schema_revision == head_revision()
    assert health.latency_ms is not None
    assert health.diagnostics.get("wal_mode") == "wal"
    assert health.diagnostics.get("journal_mode_ok") is True
    assert health.error_code is None


async def test_health_check_reports_unhealthy_when_schema_is_stale(tmp_path: Path) -> None:
    """A database behind the package migration head is reported unhealthy."""
    engine = await init_db_engine(tmp_path / "stale.db")
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("UPDATE alembic_version SET version_num = '0004_telemetry'")
        backend = SqliteStorageBackend(engine)
        health = await backend.health_check()
    finally:
        await engine.dispose()

    assert health.healthy is False
    assert health.error_code == "schema_revision_mismatch"
    assert health.schema_revision == "0004_telemetry"
    assert health.diagnostics.get("expected_schema_revision") == head_revision()
    assert health.diagnostics.get("schema_revision_ok") is False


async def test_health_check_reports_unhealthy_when_wal_inactive(tmp_path: Path) -> None:
    """A SQLite database not in WAL mode reports healthy=False with diagnostic code."""
    db_path = tmp_path / "non_wal.db"
    engine = await init_db_engine(db_path)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=DELETE;")
        backend = SqliteStorageBackend(engine)
        health = await backend.health_check()
    finally:
        await engine.dispose()

    assert health.healthy is False
    assert health.error_code == "wal_mode_inactive"
    assert health.diagnostics.get("journal_mode_ok") is False


async def test_health_check_and_operations_handle_unmigrated_db_gracefully(
    tmp_path: Path,
) -> None:
    """Missing schema surfaces StorageUnavailableError on queries and unhealthy in health_check."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'empty.db'}", future=True)
    try:
        backend = SqliteStorageBackend(engine)
        health = await backend.health_check()
        assert health.healthy is False
        assert health.error_code == "storage_unavailable"

        with pytest.raises(StorageUnavailableError):
            await backend.configs.current_revision()
    finally:
        await engine.dispose()
