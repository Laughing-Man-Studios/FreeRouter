"""Backend-agnostic domain records and read models for the storage boundary.

These types are pure Python dataclasses and enums with zero dependency on
SQLAlchemy, ``aiosqlite``, or ``sqlite3``. Secret-bearing envelope fields
(``nonce`` and ``ciphertext``) are redacted in ``__repr__`` to prevent
accidental exposure in logs or tracebacks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

__all__ = [
    "AuditEventInput",
    "AuditEventRecord",
    "AuditOutcome",
    "AuditQuery",
    "ManagedConfigRecord",
    "ManagedResourceType",
    "ModelMetricsAggregate",
    "ObservationSummary",
    "ProviderKeyEnvelopeRecord",
    "ProviderKeyMetadata",
    "ReencryptedEnvelope",
    "StorageHealth",
]


class ManagedResourceType(StrEnum):
    """Resource categories persisted in ``managed_configs``."""

    PROVIDER = "provider"
    MODEL = "model"
    ROUTING_POLICY = "routing_policy"
    QUOTA_POLICY = "quota_policy"
    COOLDOWN_POLICY = "cooldown_policy"


class AuditOutcome(StrEnum):
    """Normalized outcome of an audited administrative or security event."""

    SUCCESS = "success"
    REJECTED = "rejected"
    FAILED = "failed"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class ManagedConfigRecord:
    """A persisted managed-configuration override."""

    resource_type: str
    resource_key: str
    value: dict[str, Any]
    revision: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ProviderKeyEnvelopeRecord:
    """A persisted encrypted provider-key envelope.

    In Batch 1, ``nonce`` and ``ciphertext`` are opaque byte buffers; AES-256-GCM
    encryption and key-ring management are added in Batch 2 (#28).
    """

    provider: str
    alias: str
    schema_version: int
    key_version_id: str
    nonce: bytes
    ciphertext: bytes
    enabled: bool
    revision: int
    created_at: datetime
    updated_at: datetime

    def __repr__(self) -> str:
        return (
            f"ProviderKeyEnvelopeRecord(provider={self.provider!r}, alias={self.alias!r}, "
            f"schema_version={self.schema_version!r}, key_version_id={self.key_version_id!r}, "
            f"nonce=<redacted>, ciphertext=<redacted>, enabled={self.enabled!r}, "
            f"revision={self.revision!r})"
        )


@dataclass(frozen=True, slots=True)
class ReencryptedEnvelope:
    """Re-encrypted envelope payload for single-transaction key-version rotation."""

    provider: str
    alias: str
    schema_version: int
    key_version_id: str
    nonce: bytes
    ciphertext: bytes

    def __repr__(self) -> str:
        return (
            f"ReencryptedEnvelope(provider={self.provider!r}, alias={self.alias!r}, "
            f"schema_version={self.schema_version!r}, key_version_id={self.key_version_id!r}, "
            "nonce=<redacted>, ciphertext=<redacted>)"
        )


@dataclass(frozen=True, slots=True)
class ProviderKeyMetadata:
    """Secret-free projection of a managed provider key for Admin reads."""

    provider: str
    alias: str
    schema_version: int
    key_version_id: str
    enabled: bool
    revision: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AuditEventInput:
    """Input payload for appending an immutable audit event.

    Metadata is a closed set of typed fields rather than free-form JSON, so an
    audit row cannot carry provider-key material or request content.
    """

    occurred_at: datetime
    actor: str
    action: str
    resource_type: str
    resource_id: str
    outcome: AuditOutcome
    correlation_id: str
    revision: int | None = None
    changed_fields: tuple[str, ...] | None = None
    key_version_id: str | None = None
    reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class AuditEventRecord:
    """Persisted append-only audit event."""

    id: int
    occurred_at: datetime
    actor: str
    action: str
    resource_type: str
    resource_id: str
    outcome: AuditOutcome
    correlation_id: str
    revision: int | None = None
    changed_fields: tuple[str, ...] | None = None
    key_version_id: str | None = None
    reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class AuditQuery:
    """Filter and pagination parameters for listing audit events."""

    resource_type: str | None = None
    resource_id: str | None = None
    actor: str | None = None
    action: str | None = None
    outcome: AuditOutcome | None = None
    since: datetime | None = None
    until: datetime | None = None
    limit: int = 100
    offset: int = 0


@dataclass(frozen=True, slots=True)
class ModelMetricsAggregate:
    """Read-model projection of EWMA telemetry aggregates per ``(provider, model_id)``."""

    provider: str
    model_id: str
    latency_ms: float | None
    ttfb_ms: float | None
    success_rate: float | None
    tool_success_rate: float | None
    quota_error_ratio: float | None
    latency_samples: int
    outcome_samples: int
    tool_samples: int
    quota_samples: int
    latency_updated_at: str | None
    ttfb_updated_at: str | None
    outcome_updated_at: str | None
    tool_updated_at: str | None
    quota_updated_at: str | None
    updated_at: str


@dataclass(frozen=True, slots=True)
class ObservationSummary:
    """Aggregate operational request statistics (metadata-only, no content)."""

    total_requests: int
    by_outcome: dict[str, int]
    by_provider: dict[str, int]
    by_model: dict[str, int]
    avg_latency_ms: float | None


@dataclass(frozen=True, slots=True)
class StorageHealth:
    """Diagnostic health status reported by a :class:`StorageBackend`."""

    backend: str
    healthy: bool
    schema_revision: str | None = None
    latency_ms: float | None = None
    diagnostics: dict[str, str | int | bool | None] = field(default_factory=dict)
    error_code: str | None = None
    detail: str | None = None
