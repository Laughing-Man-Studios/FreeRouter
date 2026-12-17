"""Typed storage exceptions for the managed-router persistence boundary.

Errors raised by :mod:`free_router.storage` implementations must never embed
provider-key plaintext, ciphertext, master encryption keys, or request payload
content. They carry machine-readable ``code`` values and safe diagnostic
messages suitable for Admin API error envelopes and operational logs.
"""

from __future__ import annotations

__all__ = [
    "DuplicateRecordError",
    "RecordNotFoundError",
    "RevisionConflictError",
    "StorageError",
    "StorageIntegrityError",
    "StorageUnavailableError",
]


class StorageError(Exception):
    """Base class for persistence-layer failures."""

    code: str = "storage_error"
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if retryable is not None:
            self.retryable = retryable


class RevisionConflictError(StorageError):
    """Optimistic concurrency check failed because the expected revision is stale."""

    code = "revision_conflict"

    def __init__(
        self,
        expected_revision: int,
        actual_revision: int | None = None,
    ) -> None:
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        actual_desc = "missing" if actual_revision is None else str(actual_revision)
        super().__init__(
            f"Configuration revision conflict: expected {expected_revision}, "
            f"current is {actual_desc}."
        )


class RecordNotFoundError(StorageError):
    """Requested resource does not exist in storage."""

    code = "record_not_found"

    def __init__(self, resource_type: str, resource_id: str) -> None:
        self.resource_type = resource_type
        self.resource_id = resource_id
        super().__init__(f"{resource_type} '{resource_id}' was not found.")


class DuplicateRecordError(StorageError):
    """Attempted to create a resource whose identity already exists."""

    code = "duplicate_record"

    def __init__(self, resource_type: str, resource_id: str) -> None:
        self.resource_type = resource_type
        self.resource_id = resource_id
        super().__init__(f"{resource_type} '{resource_id}' already exists.")


class StorageUnavailableError(StorageError):
    """Persistence backend is unreachable, locked, or failing I/O."""

    code = "storage_unavailable"

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message, retryable=retryable)


class StorageIntegrityError(StorageError):
    """Persisted data or constraints are invalid or corrupted."""

    code = "storage_integrity_error"
