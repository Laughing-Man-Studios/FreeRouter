"""Tests for SecretStore lifecycle, rotation, revision conflicts, and secret isolation."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio

from free_router.db.engine import init_db_engine
from free_router.keys.errors import (
    KeyRingConfigError,
    KeyRotationError,
    KeyVersionInUseError,
    ManagedKeyDisabledError,
)
from free_router.keys.keyring import KeyRing
from free_router.keys.store import SecretStore
from free_router.storage import AuditEventInput, AuditOutcome, RevisionConflictError
from free_router.storage.sqlite import SqliteStorageBackend


@pytest_asyncio.fixture()
async def db_and_backend(tmp_path: Path) -> tuple[Path, SqliteStorageBackend]:
    db_path = tmp_path / "router.db"
    engine = await init_db_engine(db_path)
    try:
        yield db_path, SqliteStorageBackend(engine)
    finally:
        await engine.dispose()


async def test_secret_store_crud_and_plaintext_isolation(
    db_and_backend: tuple[Path, SqliteStorageBackend],
) -> None:
    db_path, backend = db_and_backend
    ring = KeyRing.from_keys(active_version="v1", keys={"v1": bytes([1]) * 32})
    store = SecretStore(backend, ring)

    sentinel = "sk-sentinel-never-persist-plaintext-12345"
    meta = await store.create_key("google", "primary", sentinel, expected_revision=0)
    assert meta.provider == "google"
    assert meta.alias == "primary"
    assert meta.key_version_id == "v1"
    assert meta.enabled is True
    assert meta.revision == 1
    assert sentinel not in repr(meta)

    # Metadata reads return provider, alias, and metadata only.
    fetched = await store.get_key_metadata("google", "primary")
    assert fetched == meta
    assert len(await store.list_key_metadata(provider="google")) == 1

    # Raw SQLite file must not contain plaintext or any fragment of it.
    raw_db = db_path.read_bytes()
    assert sentinel.encode("utf-8") not in raw_db
    assert b"12345" not in raw_db
    conn = sqlite3.connect(db_path)
    try:
        audit_count = conn.execute("SELECT count(*) FROM audit_events").fetchone()[0]
        assert audit_count == 0
    finally:
        conn.close()

    # On-demand decryption returns the original secret.
    resolved = await store.resolve_plaintext("google", "primary")
    assert resolved.get_secret_value() == sentinel

    # Disabling blocks resolution without deleting ciphertext.
    disabled = await store.set_key_enabled("google", "primary", enabled=False, expected_revision=1)
    assert disabled.enabled is False
    assert disabled.revision == 2
    with pytest.raises(ManagedKeyDisabledError):
        await store.resolve_plaintext("google", "primary")

    # Deleting removes the record and advances revision.
    rev = await store.delete_key("google", "primary", expected_revision=2)
    assert rev == 3
    assert await store.get_key_metadata("google", "primary") is None


async def test_secret_store_rotation_overlap_single_revision_and_retirement(
    db_and_backend: tuple[Path, SqliteStorageBackend],
) -> None:
    _, backend = db_and_backend
    ring_v1 = KeyRing.from_keys(active_version="v1", keys={"v1": bytes([1]) * 32})
    store_v1 = SecretStore(backend, ring_v1)

    await store_v1.create_key("google", "primary", "secret-google-1", expected_revision=0)
    await store_v1.create_key("mistral", "primary", "secret-mistral-1", expected_revision=1)

    # Overlap period: v2 is active, v1 is retained for decryption.
    ring_overlap = KeyRing.from_keys(
        active_version="v2",
        keys={"v1": bytes([1]) * 32, "v2": bytes([2]) * 32},
    )
    store_overlap = SecretStore(backend, ring_overlap)
    await store_overlap.validate_startup()

    # Old v1 records remain readable during overlap.
    assert (await store_overlap.resolve_plaintext("google", "primary")).get_secret_value() == (
        "secret-google-1"
    )

    # Cannot retire v1 while still referenced.
    assert await store_overlap.can_retire_version("v1") is False
    with pytest.raises(KeyVersionInUseError):
        await store_overlap.assert_retirable("v1")

    # Stale revision aborts rotation before any ciphertext changes.
    with pytest.raises(RevisionConflictError):
        await store_overlap.rotate_key_version(expected_revision=1, source_version_id="v1")
    assert (await backend.keys.get_metadata("google", "primary")).key_version_id == "v1"
    assert await backend.configs.current_revision() == 2

    # Valid rotation re-encrypts both keys in one transaction and bumps revision once.
    result = await store_overlap.rotate_key_version(expected_revision=2, source_version_id="v1")
    assert result.active_version_id == "v2"
    assert result.rotated_count == 2
    assert result.new_revision == 3
    assert await backend.configs.current_revision() == 3
    assert await store_overlap.can_retire_version("v1") is True

    # Retire v1: startup with only v2 succeeds and keys decrypt.
    ring_v2_only = KeyRing.from_keys(active_version="v2", keys={"v2": bytes([2]) * 32})
    store_v2 = SecretStore(backend, ring_v2_only)
    await store_v2.validate_startup()
    assert (await store_v2.resolve_plaintext("google", "primary")).get_secret_value() == (
        "secret-google-1"
    )
    assert (await store_v2.resolve_plaintext("mistral", "primary")).get_secret_value() == (
        "secret-mistral-1"
    )


async def test_rotation_no_targets_is_a_noop_and_active_source_is_rejected(
    db_and_backend: tuple[Path, SqliteStorageBackend],
) -> None:
    _, backend = db_and_backend
    ring = KeyRing.from_keys(active_version="v1", keys={"v1": bytes([1]) * 32})
    store = SecretStore(backend, ring)

    # No envelopes at all: the run succeeds without bumping the revision.
    empty = await store.rotate_key_version(expected_revision=0)
    assert empty.rotated_count == 0
    assert empty.new_revision == 0
    assert await backend.configs.current_revision() == 0

    # Unknown source version with no referencing envelopes is also a no-op.
    unknown = await store.rotate_key_version(expected_revision=0, source_version_id="v0")
    assert unknown.rotated_count == 0
    assert unknown.new_revision == 0
    assert await backend.configs.current_revision() == 0

    with pytest.raises(KeyRotationError):
        await store.rotate_key_version(expected_revision=0, source_version_id="v1")
    with pytest.raises(KeyRingConfigError):
        await store.rotate_key_version(expected_revision=0, source_version_id="Bad-Version")


async def test_key_mutations_reject_invalid_coordinates(
    db_and_backend: tuple[Path, SqliteStorageBackend],
) -> None:
    _, backend = db_and_backend
    ring = KeyRing.from_keys(active_version="v1", keys={"v1": bytes([1]) * 32})
    store = SecretStore(backend, ring)

    with pytest.raises(ValueError):
        await store.set_key_enabled("google", "not-an-alias", enabled=False, expected_revision=0)
    with pytest.raises(ValueError):
        await store.delete_key(" ", "primary", expected_revision=0)
    assert await backend.configs.current_revision() == 0


async def test_startup_validation_fails_closed_when_referenced_version_missing(
    db_and_backend: tuple[Path, SqliteStorageBackend],
) -> None:
    _, backend = db_and_backend
    ring_v1 = KeyRing.from_keys(active_version="v1", keys={"v1": bytes([1]) * 32})
    store_v1 = SecretStore(backend, ring_v1)
    await store_v1.create_key("google", "primary", "secret-google-1", expected_revision=0)
    before = await backend.keys.get_envelope("google", "primary")

    # Missing ring entirely when envelope exists -> fails closed.
    with pytest.raises(KeyRingConfigError):
        await SecretStore(backend, KeyRing.empty()).validate_startup()

    # Ring missing v1 -> fails closed without altering ciphertext.
    ring_v2_only = KeyRing.from_keys(active_version="v2", keys={"v2": bytes([2]) * 32})
    with pytest.raises(KeyRingConfigError, match="v1"):
        await SecretStore(backend, ring_v2_only).validate_startup()

    after = await backend.keys.get_envelope("google", "primary")
    assert after == before


async def test_secret_store_composes_with_external_unit_of_work(
    db_and_backend: tuple[Path, SqliteStorageBackend],
) -> None:
    """Batch 4 will wrap SecretStore mutations and audit appends in one UoW."""
    _, backend = db_and_backend
    ring = KeyRing.from_keys(active_version="v1", keys={"v1": bytes([1]) * 32})
    store = SecretStore(backend, ring)

    async with backend.transaction() as tx:
        meta = await store.create_key("google", "primary", "secret-1", expected_revision=0, uow=tx)
        await tx.audit.append(
            AuditEventInput(
                occurred_at=datetime.now(UTC),
                actor="operator",
                action="key.create",
                resource_type="provider_key",
                resource_id="google/primary",
                outcome=AuditOutcome.SUCCESS,
                correlation_id="corr-uow",
                revision=meta.revision,
                key_version_id=meta.key_version_id,
            )
        )

    assert await backend.configs.current_revision() == 1
    assert await backend.audit.count_events() == 1
