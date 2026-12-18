"""Backend-agnostic storage boundary (Issue #30).

Importing this package deliberately does not import the concrete SQLite
backend or SQLAlchemy; concrete adapters live in :mod:`free_router.storage.sqlite`.
"""

from free_router.storage.errors import (
    DuplicateRecordError,
    RecordNotFoundError,
    RevisionConflictError,
    StorageError,
    StorageIntegrityError,
    StorageUnavailableError,
)
from free_router.storage.models import (
    AuditEventInput,
    AuditEventRecord,
    AuditOutcome,
    AuditQuery,
    ManagedConfigRecord,
    ManagedResourceType,
    ModelMetricsAggregate,
    ObservationSummary,
    ProviderKeyEnvelopeRecord,
    ProviderKeyMetadata,
    ReencryptedEnvelope,
    StorageHealth,
)
from free_router.storage.protocol import (
    AuditRepository,
    ManagedConfigRepository,
    MetricsRepository,
    ProviderKeyRepository,
    QuotaRepository,
    StorageBackend,
    StorageUnitOfWork,
)

__all__ = [
    "AuditEventInput",
    "AuditEventRecord",
    "AuditOutcome",
    "AuditQuery",
    "AuditRepository",
    "DuplicateRecordError",
    "ManagedConfigRecord",
    "ManagedConfigRepository",
    "ManagedResourceType",
    "MetricsRepository",
    "ModelMetricsAggregate",
    "ObservationSummary",
    "ProviderKeyEnvelopeRecord",
    "ProviderKeyMetadata",
    "ProviderKeyRepository",
    "QuotaRepository",
    "RecordNotFoundError",
    "ReencryptedEnvelope",
    "RevisionConflictError",
    "StorageBackend",
    "StorageError",
    "StorageHealth",
    "StorageIntegrityError",
    "StorageUnavailableError",
    "StorageUnitOfWork",
]
