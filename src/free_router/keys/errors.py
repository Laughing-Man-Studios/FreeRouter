"""Typed exceptions for key-ring configuration, AEAD crypto, and secret storage."""

from __future__ import annotations

from free_router.core.config import ConfigError

__all__ = [
    "KeyCryptoError",
    "KeyRingConfigError",
    "KeyRotationError",
    "KeyVersionInUseError",
    "ManagedKeyDisabledError",
    "ManagedKeyNotFoundError",
    "SecretStoreError",
]


class SecretStoreError(Exception):
    """Base class for secret-store and key-ring failures."""

    code: str = "secret_store_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code


class KeyRingConfigError(ConfigError, SecretStoreError):
    """Runtime key-ring configuration is missing, malformed, or incomplete."""

    code = "key_ring_invalid"

    def __init__(self, message: str) -> None:
        ConfigError.__init__(self, message)
        self.message = message


class KeyCryptoError(SecretStoreError):
    """AEAD encryption, decryption, or envelope validation failed."""

    code = "key_crypto_error"


class ManagedKeyNotFoundError(SecretStoreError):
    """No managed envelope exists for the requested ``(provider, alias)``."""

    code = "managed_key_not_found"

    def __init__(self, provider: str, alias: str) -> None:
        self.provider = provider
        self.alias = alias
        super().__init__(f"Managed provider key '{provider}/{alias}' was not found.")


class ManagedKeyDisabledError(SecretStoreError):
    """The managed envelope for ``(provider, alias)`` is disabled."""

    code = "managed_key_disabled"

    def __init__(self, provider: str, alias: str) -> None:
        self.provider = provider
        self.alias = alias
        super().__init__(f"Managed provider key '{provider}/{alias}' is disabled.")


class KeyVersionInUseError(SecretStoreError):
    """A key version cannot be retired while active or still referenced."""

    code = "key_version_in_use"

    def __init__(self, version_id: str, reason: str) -> None:
        self.version_id = version_id
        super().__init__(f"Key version '{version_id}' cannot be retired: {reason}.")


class KeyRotationError(SecretStoreError):
    """Key-version rotation failed validation or post-write verification."""

    code = "key_rotation_error"
