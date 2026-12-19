"""Protocol conformance, architectural boundary, and repository contract tests (Issue #30)."""

from __future__ import annotations

import ast
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio

from free_router.core.telemetry import Observation, Outcome
from free_router.db.engine import init_db_engine
from free_router.quota.persistence import QuotaStateStore
from free_router.storage import (
    AuditEventInput,
    AuditOutcome,
    AuditQuery,
    AuditRepository,
    DuplicateRecordError,
    ManagedConfigRepository,
    ManagedResourceType,
    MetricsRepository,
    ProviderKeyEnvelopeRecord,
    ProviderKeyRepository,
    QuotaRepository,
    RecordNotFoundError,
    RevisionConflictError,
    StorageBackend,
    StorageUnitOfWork,
)
from free_router.storage.sqlite import SqliteStorageBackend
from free_router.telemetry.persistence import TelemetryStore


@pytest_asyncio.fixture()
async def backend(tmp_path: Path) -> SqliteStorageBackend:
    engine = await init_db_engine(tmp_path / "router.db")
    try:
        yield SqliteStorageBackend(engine)
    finally:
        await engine.dispose()


def test_storage_boundary_has_no_sqlite_or_sqlalchemy_imports() -> None:
    """Abstract storage modules must not depend on SQLite, aiosqlite, or SQLAlchemy."""
    forbidden = ("sqlalchemy", "aiosqlite", "sqlite3", "free_router.db")
    storage_dir = Path(__file__).resolve().parent.parent / "src" / "free_router" / "storage"
    for filename in ("errors.py", "models.py", "protocol.py"):
        tree = ast.parse((storage_dir / filename).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden), (
                        f"{filename} imports forbidden module {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                assert not node.module.startswith(forbidden), (
                    f"{filename} imports from forbidden module {node.module}"
                )


async def test_sqlite_backend_satisfies_protocols(backend: SqliteStorageBackend) -> None:
    """SqliteStorageBackend and its repositories satisfy all runtime-checkable protocols."""
    assert isinstance(backend, StorageBackend)
    assert isinstance(backend.configs, ManagedConfigRepository)
    assert isinstance(backend.keys, ProviderKeyRepository)
    assert isinstance(backend.audit, AuditRepository)
    assert isinstance(backend.quotas, QuotaRepository)
    assert isinstance(backend.metrics, MetricsRepository)

    async with backend.transaction() as tx:
        assert isinstance(tx, StorageUnitOfWork)


async def test_existing_stores_satisfy_adapted_protocols(tmp_path: Path) -> None:
    """QuotaStateStore and TelemetryStore conform to the storage boundary protocols."""
    engine = await init_db_engine(tmp_path / "stores.db")
    try:
        assert isinstance(QuotaStateStore(engine), QuotaRepository)
        assert isinstance(TelemetryStore(engine), MetricsRepository)
    finally:
        await engine.dispose()


async def test_managed_config_crud_and_revision_conflicts(backend: SqliteStorageBackend) -> None:
    """Managed configs increment deployment revision monotonically and reject stale writes."""
    assert await backend.configs.current_revision() == 0

    created = await backend.configs.upsert(
        resource_type=ManagedResourceType.ROUTING_POLICY,
        resource_key="default",
        value={"weights": {"quality": 0.7, "tool_support": 0.2, "latency": 0.1}},
        expected_revision=0,
    )
    assert created.revision == 1
    assert await backend.configs.current_revision() == 1

    fetched = await backend.configs.get(ManagedResourceType.ROUTING_POLICY, "default")
    assert fetched == created
    assert len(await backend.configs.list_all()) == 1

    # Stale revision must fail with RevisionConflictError and leave state unchanged.
    with pytest.raises(RevisionConflictError) as exc_info:
        await backend.configs.upsert(
            resource_type=ManagedResourceType.ROUTING_POLICY,
            resource_key="default",
            value={"weights": {"quality": 1.0, "tool_support": 0.0, "latency": 0.0}},
            expected_revision=0,
        )
    assert exc_info.value.expected_revision == 0
    assert exc_info.value.actual_revision == 1
    assert (await backend.configs.get(ManagedResourceType.ROUTING_POLICY, "default")) == created

    new_rev = await backend.configs.delete(
        resource_type=ManagedResourceType.ROUTING_POLICY,
        resource_key="default",
        expected_revision=1,
    )
    assert new_rev == 2
    assert await backend.configs.get(ManagedResourceType.ROUTING_POLICY, "default") is None

    with pytest.raises(RecordNotFoundError):
        await backend.configs.delete(
            resource_type=ManagedResourceType.ROUTING_POLICY,
            resource_key="default",
            expected_revision=2,
        )


async def test_provider_key_envelope_crud_and_metadata_isolation(
    backend: SqliteStorageBackend,
) -> None:
    """ProviderKeyRepository stores opaque envelopes and never exposes bytes in metadata."""
    meta = await backend.keys.create_envelope(
        provider="google",
        alias="primary",
        schema_version=1,
        key_version_id="v1",
        nonce=b"\x01" * 12,
        ciphertext=b"opaque-ciphertext-bytes",
        enabled=True,
        expected_revision=0,
    )
    assert meta.provider == "google"
    assert meta.alias == "primary"
    assert meta.revision == 1
    assert meta == await backend.keys.get_metadata("google", "primary")
    assert await backend.configs.current_revision() == 1
    assert not hasattr(meta, "nonce")
    assert not hasattr(meta, "ciphertext")

    with pytest.raises(DuplicateRecordError):
        await backend.keys.create_envelope(
            provider="google",
            alias="primary",
            schema_version=1,
            key_version_id="v1",
            nonce=b"\x02" * 12,
            ciphertext=b"other",
            expected_revision=1,
        )
    # A failed duplicate insert rolls back its revision bump.
    assert await backend.configs.current_revision() == 1

    envelope = await backend.keys.get_envelope("google", "primary")
    assert envelope is not None
    assert isinstance(envelope, ProviderKeyEnvelopeRecord)
    assert envelope.nonce == b"\x01" * 12
    assert envelope.ciphertext == b"opaque-ciphertext-bytes"
    assert "opaque-ciphertext-bytes" not in repr(envelope)
    assert "<redacted>" in repr(envelope)

    assert await backend.keys.count_by_key_version("v1") == 1
    assert len(await backend.keys.list_envelopes_by_key_version("v1")) == 1

    rotated = await backend.keys.update_envelope(
        provider="google",
        alias="primary",
        schema_version=1,
        key_version_id="v2",
        nonce=b"\x03" * 12,
        ciphertext=b"rotated-ciphertext",
        expected_revision=1,
    )
    assert rotated.key_version_id == "v2"
    assert rotated.revision == 2
    assert await backend.keys.count_by_key_version("v1") == 0
    assert await backend.keys.count_by_key_version("v2") == 1

    disabled = await backend.keys.set_enabled(
        provider="google", alias="primary", enabled=False, expected_revision=2
    )
    assert disabled.enabled is False
    assert disabled.revision == 3
    assert await backend.keys.list_metadata(enabled_only=True) == []

    deleted_rev = await backend.keys.delete_envelope(
        provider="google", alias="primary", expected_revision=3
    )
    assert deleted_rev == 4
    assert await backend.configs.current_revision() == 4
    assert await backend.keys.get_metadata("google", "primary") is None


async def test_provider_key_mutations_reject_stale_revision(backend: SqliteStorageBackend) -> None:
    """Key lifecycle writes share the deployment revision and roll back on conflict."""
    await backend.keys.create_envelope(
        provider="google",
        alias="primary",
        schema_version=1,
        key_version_id="v1",
        nonce=b"\x01" * 12,
        ciphertext=b"cipher-1",
        expected_revision=0,
    )

    with pytest.raises(RevisionConflictError) as exc_info:
        await backend.keys.set_enabled(
            provider="google", alias="primary", enabled=False, expected_revision=0
        )
    assert exc_info.value.actual_revision == 1

    envelope = await backend.keys.get_envelope("google", "primary")
    assert envelope is not None
    assert envelope.enabled is True
    assert envelope.revision == 1

    with pytest.raises(RevisionConflictError):
        await backend.keys.delete_envelope(provider="google", alias="primary", expected_revision=0)
    assert await backend.keys.get_metadata("google", "primary") is not None
    assert await backend.configs.current_revision() == 1

    with pytest.raises(RecordNotFoundError):
        await backend.keys.delete_envelope(provider="mistral", alias="primary", expected_revision=1)
    # Missing-record delete rolls back its revision bump.
    assert await backend.configs.current_revision() == 1


async def test_provider_key_alias_is_scoped_to_provider(backend: SqliteStorageBackend) -> None:
    """The same alias is a distinct key under two providers."""
    await backend.keys.create_envelope(
        provider="google",
        alias="primary",
        schema_version=1,
        key_version_id="v1",
        nonce=b"\x01" * 12,
        ciphertext=b"google-cipher",
        expected_revision=0,
    )
    await backend.keys.create_envelope(
        provider="mistral",
        alias="primary",
        schema_version=1,
        key_version_id="v1",
        nonce=b"\x02" * 12,
        ciphertext=b"mistral-cipher",
        expected_revision=1,
    )

    assert await backend.keys.get_metadata("google", "primary") is not None
    assert await backend.keys.get_metadata("mistral", "primary") is not None
    assert len(await backend.keys.list_metadata()) == 2

    await backend.keys.delete_envelope(provider="google", alias="primary", expected_revision=2)
    assert await backend.keys.get_metadata("google", "primary") is None
    mistral = await backend.keys.get_envelope("mistral", "primary")
    assert mistral is not None
    assert mistral.ciphertext == b"mistral-cipher"


def test_telemetry_and_storage_import_without_order_dependency() -> None:
    """Each storage and telemetry module must import cleanly in a fresh interpreter."""
    for module in (
        "free_router.telemetry",
        "free_router.telemetry.persistence",
        "free_router.storage",
        "free_router.storage.models",
        "free_router.storage.protocol",
        "free_router.storage.errors",
    ):
        result = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{module} failed to import: {result.stderr}"


def test_storage_boundary_package_does_not_import_sqlalchemy() -> None:
    """Importing the abstract boundary must not pull in the concrete SQLite stack."""
    code = (
        "import sys, free_router.storage; "
        "assert 'sqlalchemy' not in sys.modules, 'sqlalchemy imported'; "
        "assert 'aiosqlite' not in sys.modules, 'aiosqlite imported'"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


async def test_audit_repository_is_append_only_with_retention_pruning(
    backend: SqliteStorageBackend,
) -> None:
    """AuditRepository exposes append/list/count/prune only and prunes solely by cutoff."""
    assert not hasattr(backend.audit, "update")
    assert not hasattr(backend.audit, "delete")

    now = datetime.now(UTC)
    old_ts = now - timedelta(days=100)

    await backend.audit.append(
        AuditEventInput(
            occurred_at=old_ts,
            actor="operator",
            action="config.update",
            resource_type="routing_policy",
            resource_id="default",
            outcome=AuditOutcome.SUCCESS,
            correlation_id="req-old",
        )
    )
    await backend.audit.append(
        AuditEventInput(
            occurred_at=now,
            actor="operator",
            action="key.create",
            resource_type="provider_key",
            resource_id="google/primary",
            outcome=AuditOutcome.SUCCESS,
            correlation_id="req-new",
            revision=3,
            changed_fields=("routing.weights.quality",),
            key_version_id="v1",
            reason_code="applied",
        )
    )

    assert await backend.audit.count_events() == 2
    filtered = await backend.audit.list_events(AuditQuery(resource_type="provider_key"))
    assert len(filtered) == 1
    assert filtered[0].correlation_id == "req-new"
    assert filtered[0].revision == 3
    assert filtered[0].changed_fields == ("routing.weights.quality",)
    assert filtered[0].key_version_id == "v1"
    assert filtered[0].reason_code == "applied"
    assert not hasattr(filtered[0], "details")

    pruned = await backend.audit.prune_older_than(now - timedelta(days=90))
    assert pruned == 1
    assert await backend.audit.count_events() == 1


async def test_metrics_repository_read_models(backend: SqliteStorageBackend) -> None:
    """MetricsRepository returns aggregate operational metadata with no request content."""
    obs = Observation(
        provider="google",
        model_id="gemini-2.5-flash",
        outcome=Outcome.SUCCESS,
        latency_ms=150.0,
    )
    await backend.metrics.write_observation(
        obs,
        {
            "provider": "google",
            "model_id": "gemini-2.5-flash",
            "latency_ms": 150.0,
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

    aggregates = await backend.metrics.list_model_aggregates()
    assert len(aggregates) == 1
    assert aggregates[0].provider == "google"
    assert aggregates[0].latency_ms == pytest.approx(150.0)

    summary = await backend.metrics.summarize_observations()
    assert summary.total_requests == 1
    assert summary.by_outcome == {"success": 1}
    assert summary.by_provider == {"google": 1}
    assert summary.avg_latency_ms == pytest.approx(150.0)


async def test_audit_query_filters_ordering_and_pagination(
    backend: SqliteStorageBackend,
) -> None:
    """Audit queries filter by metadata fields, order by event time, and paginate."""
    base = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)

    async def add(
        *,
        occurred_at: datetime,
        actor: str,
        action: str,
        outcome: AuditOutcome,
        correlation_id: str,
    ) -> None:
        await backend.audit.append(
            AuditEventInput(
                occurred_at=occurred_at,
                actor=actor,
                action=action,
                resource_type="provider_key",
                resource_id="google/primary",
                outcome=outcome,
                correlation_id=correlation_id,
            )
        )

    # Appended out of chronological order: newest id is oldest event.
    await add(
        occurred_at=base,
        actor="operator",
        action="key.create",
        outcome=AuditOutcome.SUCCESS,
        correlation_id="newest",
    )
    await add(
        occurred_at=base - timedelta(hours=2),
        actor="operator",
        action="key.rotate",
        outcome=AuditOutcome.REJECTED,
        correlation_id="oldest",
    )
    await add(
        occurred_at=base - timedelta(hours=1),
        actor="admin",
        action="key.create",
        outcome=AuditOutcome.SUCCESS,
        correlation_id="middle",
    )

    ordered = await backend.audit.list_events()
    assert [e.correlation_id for e in ordered] == ["newest", "middle", "oldest"]

    assert [
        e.correlation_id for e in await backend.audit.list_events(AuditQuery(actor="admin"))
    ] == ["middle"]
    assert [
        e.correlation_id for e in await backend.audit.list_events(AuditQuery(action="key.create"))
    ] == ["newest", "middle"]
    assert [
        e.correlation_id
        for e in await backend.audit.list_events(AuditQuery(outcome=AuditOutcome.REJECTED))
    ] == ["oldest"]

    # `since` given with a non-UTC offset must be normalized before comparison.
    since_offset = (base - timedelta(hours=1, minutes=30)).astimezone(timezone(timedelta(hours=5)))
    window = await backend.audit.list_events(AuditQuery(since=since_offset, until=base))
    assert [e.correlation_id for e in window] == ["newest", "middle"]

    page = await backend.audit.list_events(AuditQuery(limit=1, offset=1))
    assert [e.correlation_id for e in page] == ["middle"]
    assert await backend.audit.count_events(AuditQuery(actor="operator")) == 2


async def test_summarize_observations_normalizes_non_utc_since(
    backend: SqliteStorageBackend,
) -> None:
    """A `since` timestamp with a non-UTC offset filters at the same UTC instant."""
    observed_at = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    obs = Observation(
        provider="google",
        model_id="gemini-2.5-flash",
        outcome=Outcome.SUCCESS,
        recorded_at=observed_at,
    )
    await backend.metrics.record_observation(obs)

    same_instant_plus_five = observed_at.astimezone(timezone(timedelta(hours=5)))
    summary = await backend.metrics.summarize_observations(since=same_instant_plus_five)
    assert summary.total_requests == 1
