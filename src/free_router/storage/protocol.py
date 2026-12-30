"""StorageBackend protocol and per-aggregate repository contracts.

Admin services and core domain components depend on these protocols rather than
SQLite, ``aiosqlite``, or SQLAlchemy directly (ADR-0014, Issue #30).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from free_router.storage.models import (
    AuditEventInput,
    AuditEventRecord,
    AuditQuery,
    DecisionDetailRecord,
    DecisionQuery,
    DecisionSummaryRecord,
    ManagedConfigRecord,
    ModelMetricsAggregate,
    ObservationSummary,
    ProviderKeyEnvelopeRecord,
    ProviderKeyMetadata,
    ReencryptedEnvelope,
    StorageHealth,
    WindowedStatsSummary,
)

if TYPE_CHECKING:
    from free_router.core.telemetry import Observation

__all__ = [
    "AuditRepository",
    "ManagedConfigRepository",
    "MetricsRepository",
    "ProviderKeyRepository",
    "QuotaRepository",
    "StorageBackend",
    "StorageUnitOfWork",
]


@runtime_checkable
class ManagedConfigRepository(Protocol):
    """Repository for managed configuration overrides and monotonic revisions."""

    async def current_revision(self) -> int:
        """Return the current deployment-wide configuration revision."""
        ...

    async def advance_revision(
        self,
        *,
        expected_revision: int,
        updated_at: datetime | None = None,
    ) -> int:
        """Atomically increment the deployment revision if ``expected_revision`` matches."""
        ...

    async def get(self, resource_type: str, resource_key: str) -> ManagedConfigRecord | None:
        """Fetch one managed configuration record, or ``None`` if absent."""
        ...

    async def list_all(self, *, resource_type: str | None = None) -> list[ManagedConfigRecord]:
        """List managed configuration records, optionally filtered by ``resource_type``."""
        ...

    async def upsert(
        self,
        *,
        resource_type: str,
        resource_key: str,
        value: Mapping[str, Any],
        expected_revision: int,
        now: datetime | None = None,
    ) -> ManagedConfigRecord:
        """Atomically check/bump revision and insert or replace a managed config record."""
        ...

    async def delete(
        self,
        *,
        resource_type: str,
        resource_key: str,
        expected_revision: int,
        now: datetime | None = None,
    ) -> int:
        """Atomically check/bump revision and delete a managed config record."""
        ...

    async def upsert_many(
        self,
        *,
        records: Sequence[tuple[str, str, Mapping[str, Any]]],
        expected_revision: int,
        now: datetime | None = None,
    ) -> list[ManagedConfigRecord]:
        """Atomically check/bump the revision once and upsert several config records."""
        ...


@runtime_checkable
class ProviderKeyRepository(Protocol):
    """Repository for encrypted provider-key envelopes and secret-free metadata."""

    async def get_envelope(self, provider: str, alias: str) -> ProviderKeyEnvelopeRecord | None:
        """Fetch the full encrypted envelope for ``(provider, alias)``, or ``None``."""
        ...

    async def get_metadata(self, provider: str, alias: str) -> ProviderKeyMetadata | None:
        """Fetch secret-free metadata for ``(provider, alias)``, or ``None``."""
        ...

    async def list_metadata(
        self,
        *,
        provider: str | None = None,
        enabled_only: bool = False,
    ) -> list[ProviderKeyMetadata]:
        """List secret-free key metadata, optionally filtered by provider or enabled state."""
        ...

    async def list_envelopes_by_key_version(
        self, key_version_id: str
    ) -> list[ProviderKeyEnvelopeRecord]:
        """List all envelopes encrypted under ``key_version_id`` (used for key rotation)."""
        ...

    async def count_by_key_version(self, key_version_id: str) -> int:
        """Count envelopes still referencing ``key_version_id``."""
        ...

    async def create_envelope(
        self,
        *,
        provider: str,
        alias: str,
        schema_version: int,
        key_version_id: str,
        nonce: bytes,
        ciphertext: bytes,
        enabled: bool = True,
        expected_revision: int,
        now: datetime | None = None,
    ) -> ProviderKeyMetadata:
        """Atomically check/bump the deployment revision and insert a new envelope."""
        ...

    async def update_envelope(
        self,
        *,
        provider: str,
        alias: str,
        schema_version: int,
        key_version_id: str,
        nonce: bytes,
        ciphertext: bytes,
        enabled: bool | None = None,
        expected_revision: int,
        now: datetime | None = None,
    ) -> ProviderKeyMetadata:
        """Atomically check/bump the deployment revision and replace an envelope."""
        ...

    async def set_enabled(
        self,
        *,
        provider: str,
        alias: str,
        enabled: bool,
        expected_revision: int,
        now: datetime | None = None,
    ) -> ProviderKeyMetadata:
        """Atomically check/bump the deployment revision and enable/disable a key."""
        ...

    async def delete_envelope(
        self,
        *,
        provider: str,
        alias: str,
        expected_revision: int,
        now: datetime | None = None,
    ) -> int:
        """Atomically check/bump the revision and delete a managed provider key."""
        ...

    async def reencrypt_envelopes(
        self,
        updates: Sequence[ReencryptedEnvelope],
        *,
        expected_revision: int,
        now: datetime | None = None,
    ) -> int:
        """Atomically check/bump the revision once and update re-encrypted envelopes."""
        ...


@runtime_checkable
class AuditRepository(Protocol):
    """Append-only repository for administrative and security audit events.

    Exposes append, list/count, and retention pruning only; there is no update
    or single-record delete API.
    """

    async def append(self, event: AuditEventInput) -> AuditEventRecord:
        """Append one immutable audit event and return the persisted record."""
        ...

    async def list_events(self, query: AuditQuery | None = None) -> list[AuditEventRecord]:
        """List audit events matching ``query`` ordered newest-first."""
        ...

    async def count_events(self, query: AuditQuery | None = None) -> int:
        """Count audit events matching ``query``."""
        ...

    async def prune_older_than(self, cutoff: datetime) -> int:
        """Delete audit events older than ``cutoff`` (sole deletion path)."""
        ...


@runtime_checkable
class QuotaRepository(Protocol):
    """Repository for durable quota windows, cooldowns, model status, and key LRU state."""

    async def load_windows(self) -> list[dict[str, Any]]:
        """Load all persisted quota window rows."""
        ...

    async def load_cooldowns(self) -> list[dict[str, Any]]:
        """Load all persisted cooldown rows."""
        ...

    async def load_model_status(self) -> list[dict[str, Any]]:
        """Load all persisted model-status rows."""
        ...

    async def load_key_state(self) -> list[dict[str, Any]]:
        """Load all persisted key-state rows."""
        ...

    async def save_windows(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Upsert quota window rows."""
        ...

    async def save_cooldown(self, row: Mapping[str, Any]) -> None:
        """Upsert one cooldown row."""
        ...

    async def save_model_status(self, row: Mapping[str, Any]) -> None:
        """Upsert one model-status row."""
        ...

    async def save_key_state(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Upsert key-state rows."""
        ...


@runtime_checkable
class MetricsRepository(Protocol):
    """Repository for telemetry observations, EWMA aggregates, and Admin read models."""

    async def write_observation(
        self, obs: Observation, aggregate_row: dict[str, Any] | None
    ) -> None:
        """Insert one observation and upsert its aggregate atomically."""
        ...

    async def record_observation(self, obs: Observation) -> None:
        """Append one observation row."""
        ...

    async def upsert_aggregate(self, row: dict[str, Any]) -> None:
        """Upsert one aggregate row."""
        ...

    async def load_aggregates(self) -> list[dict[str, Any]]:
        """Load all raw aggregate rows."""
        ...

    async def prune_observations(self) -> int:
        """Prune old or excess observations according to retention policy."""
        ...

    async def list_model_aggregates(self) -> list[ModelMetricsAggregate]:
        """Return typed EWMA aggregate read models for Admin statistics."""
        ...

    async def summarize_observations(self, *, since: datetime | None = None) -> ObservationSummary:
        """Return aggregate request statistics (metadata-only, no content)."""
        ...

    async def summarize_window(
        self, window: str, *, now: datetime | None = None
    ) -> WindowedStatsSummary:
        """Return time-windowed request statistics with latency percentiles."""
        ...

    async def list_decisions(self, query: DecisionQuery) -> tuple[list[DecisionSummaryRecord], int]:
        """List non-null ``free`` routing decision observations newest-first."""
        ...

    async def get_decision(self, decision_id: int) -> DecisionDetailRecord | None:
        """Return full metadata-only detail for one ``free`` decision, or ``None``."""
        ...


@runtime_checkable
class StorageUnitOfWork(Protocol):
    """Transactional scope sharing one atomic database transaction across repositories."""

    @property
    def configs(self) -> ManagedConfigRepository: ...

    @property
    def keys(self) -> ProviderKeyRepository: ...

    @property
    def audit(self) -> AuditRepository: ...

    @property
    def quotas(self) -> QuotaRepository: ...

    @property
    def metrics(self) -> MetricsRepository: ...


@runtime_checkable
class StorageBackend(Protocol):
    """Top-level storage abstraction for all managed and operational persistence."""

    @property
    def backend_name(self) -> str: ...

    @property
    def configs(self) -> ManagedConfigRepository: ...

    @property
    def keys(self) -> ProviderKeyRepository: ...

    @property
    def audit(self) -> AuditRepository: ...

    @property
    def quotas(self) -> QuotaRepository: ...

    @property
    def metrics(self) -> MetricsRepository: ...

    def transaction(self) -> AbstractAsyncContextManager[StorageUnitOfWork]:
        """Open an atomic unit-of-work transaction across repositories."""
        ...

    async def health_check(self) -> StorageHealth:
        """Run backend-appropriate health and schema diagnostics."""
        ...
