"""AES-256-GCM envelope encryption and decryption for provider API keys (ADR-0015)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

from free_router.keys.errors import KeyCryptoError
from free_router.keys.keyring import KeyRing
from free_router.storage.models import ProviderKeyEnvelopeRecord

__all__ = [
    "ENVELOPE_SCHEMA_VERSION",
    "MIN_CIPHERTEXT_BYTES",
    "NONCE_BYTES",
    "EncryptedEnvelope",
    "build_envelope_aad",
    "decrypt_provider_key",
    "encrypt_provider_key",
]

ENVELOPE_SCHEMA_VERSION = 1
NONCE_BYTES = 12
MIN_CIPHERTEXT_BYTES = 16  # AES-GCM 128-bit authentication tag


@dataclass(frozen=True, slots=True)
class EncryptedEnvelope:
    """In-memory AEAD envelope produced by :func:`encrypt_provider_key`."""

    schema_version: int
    key_version_id: str
    nonce: bytes
    ciphertext: bytes

    def __repr__(self) -> str:
        return (
            f"EncryptedEnvelope(schema_version={self.schema_version!r}, "
            f"key_version_id={self.key_version_id!r}, nonce=<redacted>, ciphertext=<redacted>)"
        )


def build_envelope_aad(
    schema_version: int,
    provider: str,
    alias: str,
    key_version_id: str,
) -> bytes:
    """Build canonical AAD binding schema version, provider, alias, and key-version id."""
    return json.dumps(
        [schema_version, provider, alias, key_version_id],
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def encrypt_provider_key(
    *,
    key_ring: KeyRing,
    provider: str,
    alias: str,
    plaintext: str,
) -> EncryptedEnvelope:
    """Encrypt a provider API key with AES-256-GCM using the ring's active version."""
    if not provider or not provider.strip():
        raise KeyCryptoError("Provider name must not be empty.")
    if not alias or not alias.strip():
        raise KeyCryptoError("Key alias must not be empty.")
    if not plaintext:
        raise KeyCryptoError("Provider key plaintext must not be empty.")

    version_id, master_key = key_ring.active_key()
    nonce = os.urandom(NONCE_BYTES)
    aad = build_envelope_aad(ENVELOPE_SCHEMA_VERSION, provider, alias, version_id)
    ciphertext = AESGCM(master_key).encrypt(nonce, plaintext.encode("utf-8"), aad)
    return EncryptedEnvelope(
        schema_version=ENVELOPE_SCHEMA_VERSION,
        key_version_id=version_id,
        nonce=nonce,
        ciphertext=ciphertext,
    )


def decrypt_provider_key(
    *,
    key_ring: KeyRing,
    envelope: ProviderKeyEnvelopeRecord,
) -> SecretStr:
    """Decrypt a persisted provider-key envelope, failing closed on any mismatch."""
    if envelope.schema_version != ENVELOPE_SCHEMA_VERSION:
        raise KeyCryptoError(
            f"Unsupported envelope schema version {envelope.schema_version} "
            f"for '{envelope.provider}/{envelope.alias}'."
        )
    if len(envelope.nonce) != NONCE_BYTES:
        raise KeyCryptoError(
            f"Malformed envelope nonce for '{envelope.provider}/{envelope.alias}'."
        )
    if len(envelope.ciphertext) < MIN_CIPHERTEXT_BYTES:
        raise KeyCryptoError(
            f"Malformed envelope ciphertext for '{envelope.provider}/{envelope.alias}'."
        )

    master_key = key_ring.get(envelope.key_version_id)
    if master_key is None:
        raise KeyCryptoError(
            f"Key version '{envelope.key_version_id}' is not configured in the active key ring "
            f"for '{envelope.provider}/{envelope.alias}'."
        )

    aad = build_envelope_aad(
        envelope.schema_version,
        envelope.provider,
        envelope.alias,
        envelope.key_version_id,
    )
    try:
        plaintext_bytes = AESGCM(master_key).decrypt(envelope.nonce, envelope.ciphertext, aad)
    except InvalidTag as exc:
        raise KeyCryptoError(
            f"AEAD authentication failed for '{envelope.provider}/{envelope.alias}' "
            f"(key_version_id='{envelope.key_version_id}')."
        ) from exc

    try:
        plaintext = plaintext_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KeyCryptoError(
            f"Decrypted key material for '{envelope.provider}/{envelope.alias}' is not valid UTF-8."
        ) from exc

    if not plaintext:
        raise KeyCryptoError(
            f"Decrypted key material for '{envelope.provider}/{envelope.alias}' is empty."
        )
    return SecretStr(plaintext)
