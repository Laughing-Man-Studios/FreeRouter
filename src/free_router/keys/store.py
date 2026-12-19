"""Internal secret-store service layer for encrypted provider keys (Issue #28)."""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime

from pydantic import SecretStr

from free_router.core.config import KEY_ALIAS_PATTERN
from free_router.keys.crypto import decrypt_provider_key, encrypt_provider_key
from free_router.keys.errors import (
    KeyCryptoError,
    KeyRingConfigError,
    KeyRotationError,
    KeyVersionInUseError,
    ManagedKeyDisabledError,
    ManagedKeyNotFoundError,
)
from free_router.keys.keyring import KeyRing, validate_version_id
from free_router.storage.errors import RevisionConflictError
from free_router.storage.models import ProviderKeyMetadata, ReencryptedEnvelope
from free_router.storage.protocol import StorageBackend, StorageUnitOfWork

__all__ = [
    "KeyVersionRotationResult",
    "SecretStore",
]


@dataclass(frozen=True, slots=True)
class KeyVersionRotationResult:
    """Outcome of a single-transaction key-version rotation run."""

    active_version_id: str
    rotated_count: int
    new_revision: int
    rotated_keys: tuple[tuple[str, str], ...]


def _validate_provider(provider: str) -> str:
    cleaned = provider.strip()
    if not cleaned:
        raise ValueError("Provider name must not be empty.")
    return cleaned


def _validate_alias(alias: str) -> str:
    if not KEY_ALIAS_PATTERN.match(alias):
        raise ValueError(f"Invalid key alias '{alias}': must match {KEY_ALIAS_PATTERN.pattern}.")
    return alias


class SecretStore:
    """Internal service managing encrypted provider-key envelopes and rotation.

    Depends strictly on :class:`StorageBackend` / :class:`StorageUnitOfWork`.
    Batch 2 exposes no HTTP routes and writes no audit events; Batch 4 wraps
    externally reachable mutations and their audit events in one unit of work.
    """

    def __init__(
        self,
        storage: StorageBackend,
        key_ring: KeyRing,
        *,
        on_decrypt_failure: Callable[[str, str, str, str], Awaitable[None]] | None = None,
    ) -> None:
        self._storage = storage
        self._key_ring = key_ring
        self._on_decrypt_failure = on_decrypt_failure

    def set_decrypt_failure_hook(
        self,
        hook: Callable[[str, str, str, str], Awaitable[None]] | None,
    ) -> None:
        """Register an optional callback invoked on envelope decryption failures."""
        self._on_decrypt_failure = hook

    @property
    def key_ring(self) -> KeyRing:
        """The runtime master key ring."""
        return self._key_ring

    @asynccontextmanager
    async def _uow(self, uow: StorageUnitOfWork | None) -> AsyncIterator[StorageUnitOfWork]:
        if uow is not None:
            yield uow
            return
        async with self._storage.transaction() as tx:
            yield tx

    async def validate_startup(self) -> None:
        """Fail closed if persisted envelopes reference missing or unconfigured key versions."""
        records = await self._storage.keys.list_metadata()
        if not records:
            return

        if self._key_ring.is_empty:
            raise KeyRingConfigError(
                "Persisted provider-key envelopes exist, but no master key ring is configured."
            )

        # Ensure an active version is configured when managed envelopes exist.
        self._key_ring.active_key()

        missing_versions = sorted(
            {rec.key_version_id for rec in records if rec.key_version_id not in self._key_ring}
        )
        if missing_versions:
            raise KeyRingConfigError(
                "Persisted provider-key envelopes reference unconfigured key version(s): "
                + ", ".join(missing_versions)
            )

    async def create_key(
        self,
        provider: str,
        alias: str,
        plaintext_key: str,
        *,
        enabled: bool = True,
        expected_revision: int,
        now: datetime | None = None,
        uow: StorageUnitOfWork | None = None,
    ) -> ProviderKeyMetadata:
        """Encrypt and persist a new managed provider key."""
        prov = _validate_provider(provider)
        key_alias = _validate_alias(alias)
        envelope = encrypt_provider_key(
            key_ring=self._key_ring,
            provider=prov,
            alias=key_alias,
            plaintext=plaintext_key,
        )
        async with self._uow(uow) as tx:
            return await tx.keys.create_envelope(
                provider=prov,
                alias=key_alias,
                schema_version=envelope.schema_version,
                key_version_id=envelope.key_version_id,
                nonce=envelope.nonce,
                ciphertext=envelope.ciphertext,
                enabled=enabled,
                expected_revision=expected_revision,
                now=now,
            )

    async def rotate_key_secret(
        self,
        provider: str,
        alias: str,
        plaintext_key: str,
        *,
        enabled: bool | None = None,
        expected_revision: int,
        now: datetime | None = None,
        uow: StorageUnitOfWork | None = None,
    ) -> ProviderKeyMetadata:
        """Replace an existing managed key's secret using the active key-ring version."""
        prov = _validate_provider(provider)
        key_alias = _validate_alias(alias)
        envelope = encrypt_provider_key(
            key_ring=self._key_ring,
            provider=prov,
            alias=key_alias,
            plaintext=plaintext_key,
        )
        async with self._uow(uow) as tx:
            return await tx.keys.update_envelope(
                provider=prov,
                alias=key_alias,
                schema_version=envelope.schema_version,
                key_version_id=envelope.key_version_id,
                nonce=envelope.nonce,
                ciphertext=envelope.ciphertext,
                enabled=enabled,
                expected_revision=expected_revision,
                now=now,
            )

    async def get_key_metadata(self, provider: str, alias: str) -> ProviderKeyMetadata | None:
        """Return secret-free metadata for ``(provider, alias)``, or ``None``."""
        return await self._storage.keys.get_metadata(provider, alias)

    async def list_key_metadata(
        self,
        *,
        provider: str | None = None,
        enabled_only: bool = False,
    ) -> list[ProviderKeyMetadata]:
        """List secret-free metadata for managed provider keys."""
        return await self._storage.keys.list_metadata(provider=provider, enabled_only=enabled_only)

    async def set_key_enabled(
        self,
        provider: str,
        alias: str,
        *,
        enabled: bool,
        expected_revision: int,
        now: datetime | None = None,
        uow: StorageUnitOfWork | None = None,
    ) -> ProviderKeyMetadata:
        """Enable or disable a managed provider key atomically against ``expected_revision``."""
        prov = _validate_provider(provider)
        key_alias = _validate_alias(alias)
        async with self._uow(uow) as tx:
            return await tx.keys.set_enabled(
                provider=prov,
                alias=key_alias,
                enabled=enabled,
                expected_revision=expected_revision,
                now=now,
            )

    async def delete_key(
        self,
        provider: str,
        alias: str,
        *,
        expected_revision: int,
        now: datetime | None = None,
        uow: StorageUnitOfWork | None = None,
    ) -> int:
        """Delete a managed provider key atomically against ``expected_revision``."""
        prov = _validate_provider(provider)
        key_alias = _validate_alias(alias)
        async with self._uow(uow) as tx:
            return await tx.keys.delete_envelope(
                provider=prov,
                alias=key_alias,
                expected_revision=expected_revision,
                now=now,
            )

    async def resolve_plaintext(self, provider: str, alias: str) -> SecretStr:
        """Decrypt a managed key on demand for outbound dispatch (no caching)."""
        envelope = await self._storage.keys.get_envelope(provider, alias)
        if envelope is None:
            raise ManagedKeyNotFoundError(provider, alias)
        if not envelope.enabled:
            raise ManagedKeyDisabledError(provider, alias)
        try:
            return decrypt_provider_key(key_ring=self._key_ring, envelope=envelope)
        except KeyCryptoError:
            if self._on_decrypt_failure is not None:
                try:
                    await self._on_decrypt_failure(
                        provider, alias, envelope.key_version_id, "key_crypto_error"
                    )
                except Exception:
                    pass
            raise

    async def rotate_key_version(
        self,
        *,
        expected_revision: int,
        source_version_id: str | None = None,
        now: datetime | None = None,
        uow: StorageUnitOfWork | None = None,
    ) -> KeyVersionRotationResult:
        """Re-encrypt envelopes to the active key version in one transaction.

        Checks ``expected_revision`` before rewriting anything, verifies every
        rewritten envelope decrypts to the same plaintext, and advances the
        deployment revision once. A run with nothing to re-encrypt leaves the
        revision unchanged.
        """
        active_version_id, _ = self._key_ring.active_key()
        if source_version_id is not None:
            validate_version_id(source_version_id, source="source_version_id")
            if source_version_id == active_version_id:
                raise KeyRotationError(
                    f"Key version '{source_version_id}' is already active; nothing to rotate."
                )

        async with self._uow(uow) as tx:
            current_rev = await tx.configs.current_revision()
            if current_rev != expected_revision:
                raise RevisionConflictError(
                    expected_revision=expected_revision,
                    actual_revision=current_rev,
                )

            if source_version_id is not None:
                targets = await tx.keys.list_envelopes_by_key_version(source_version_id)
            else:
                all_meta = await tx.keys.list_metadata()
                targets = []
                for meta in all_meta:
                    if meta.key_version_id != active_version_id:
                        env = await tx.keys.get_envelope(meta.provider, meta.alias)
                        if env is not None:
                            targets.append(env)

            if not targets:
                return KeyVersionRotationResult(
                    active_version_id=active_version_id,
                    rotated_count=0,
                    new_revision=current_rev,
                    rotated_keys=(),
                )

            plaintext_by_pair: dict[tuple[str, str], SecretStr] = {}
            updates: list[ReencryptedEnvelope] = []
            for env in targets:
                plaintext = decrypt_provider_key(key_ring=self._key_ring, envelope=env)
                plaintext_by_pair[(env.provider, env.alias)] = plaintext
                reencrypted = encrypt_provider_key(
                    key_ring=self._key_ring,
                    provider=env.provider,
                    alias=env.alias,
                    plaintext=plaintext.get_secret_value(),
                )
                updates.append(
                    ReencryptedEnvelope(
                        provider=env.provider,
                        alias=env.alias,
                        schema_version=reencrypted.schema_version,
                        key_version_id=reencrypted.key_version_id,
                        nonce=reencrypted.nonce,
                        ciphertext=reencrypted.ciphertext,
                    )
                )

            new_rev = await tx.keys.reencrypt_envelopes(
                updates,
                expected_revision=expected_revision,
                now=now,
            )

            for item in updates:
                persisted = await tx.keys.get_envelope(item.provider, item.alias)
                if persisted is None or persisted.key_version_id != active_version_id:
                    raise KeyRotationError(
                        f"Rotation verification failed for '{item.provider}/{item.alias}'."
                    )
                verified_plaintext = decrypt_provider_key(
                    key_ring=self._key_ring,
                    envelope=persisted,
                )
                expected_plaintext = plaintext_by_pair[(item.provider, item.alias)]
                if not hmac.compare_digest(
                    verified_plaintext.get_secret_value().encode("utf-8"),
                    expected_plaintext.get_secret_value().encode("utf-8"),
                ):
                    raise KeyRotationError(
                        f"Rotated plaintext mismatch for '{item.provider}/{item.alias}'."
                    )

            if source_version_id is not None:
                remaining = await tx.keys.count_by_key_version(source_version_id)
                if remaining != 0:
                    raise KeyRotationError(
                        f"Key version '{source_version_id}' still has {remaining} envelope(s)."
                    )

            return KeyVersionRotationResult(
                active_version_id=active_version_id,
                rotated_count=len(updates),
                new_revision=new_rev,
                rotated_keys=tuple((u.provider, u.alias) for u in updates),
            )

    async def can_retire_version(self, version_id: str) -> bool:
        """Return ``True`` only when ``version_id`` is not active and has zero envelopes."""
        if version_id == self._key_ring.active_version:
            return False
        return (await self._storage.keys.count_by_key_version(version_id)) == 0

    async def assert_retirable(self, version_id: str) -> None:
        """Raise :class:`KeyVersionInUseError` if ``version_id`` is active or referenced."""
        if version_id == self._key_ring.active_version:
            raise KeyVersionInUseError(version_id, "version is currently active")
        count = await self._storage.keys.count_by_key_version(version_id)
        if count > 0:
            raise KeyVersionInUseError(version_id, f"still referenced by {count} envelope(s)")
