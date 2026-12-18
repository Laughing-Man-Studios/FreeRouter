"""Tests for runtime key-ring configuration and AES-256-GCM AEAD envelopes (T117, T120)."""

from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from free_router.keys.crypto import (
    ENVELOPE_SCHEMA_VERSION,
    NONCE_BYTES,
    decrypt_provider_key,
    encrypt_provider_key,
)
from free_router.keys.errors import KeyCryptoError, KeyRingConfigError
from free_router.keys.keyring import KeyRing, load_key_ring_from_env
from free_router.storage.models import ProviderKeyEnvelopeRecord


def _b64_key(byte_val: int) -> str:
    return base64.b64encode(bytes([byte_val]) * 32).decode("ascii")


def test_empty_env_returns_empty_key_ring() -> None:
    ring = load_key_ring_from_env({})
    assert ring.is_empty is True
    assert ring.active_version is None
    assert ring.versions == ()


def test_load_key_ring_from_env_vars() -> None:
    ring = load_key_ring_from_env(
        {
            "ROUTER_KEY_RING_ACTIVE": "v2",
            "ROUTER_KEY_RING_V1": _b64_key(1),
            "ROUTER_KEY_RING_V2": _b64_key(2),
        }
    )
    assert not ring.is_empty
    assert ring.active_version == "v2"
    assert ring.versions == ("v1", "v2")
    assert ring.get("v1") == bytes([1]) * 32
    assert ring.active_key() == ("v2", bytes([2]) * 32)
    assert "v1" in repr(ring)
    assert _b64_key(1) not in repr(ring)


def test_load_key_ring_from_json_file(tmp_path: Path) -> None:
    ring_file = tmp_path / "keyring.json"
    ring_file.write_text(
        json.dumps({"active": "v1", "keys": {"v1": _b64_key(7), "v0": _b64_key(6)}}),
        encoding="utf-8",
    )
    ring = load_key_ring_from_env({"ROUTER_KEY_RING_FILE": str(ring_file)})
    assert ring.active_version == "v1"
    assert ring.versions == ("v0", "v1")
    assert ring.get("v0") == bytes([6]) * 32


def test_env_and_file_forms_are_mutually_exclusive(tmp_path: Path) -> None:
    ring_file = tmp_path / "keyring.json"
    ring_file.write_text(
        json.dumps({"active": "v1", "keys": {"v1": _b64_key(1)}}),
        encoding="utf-8",
    )
    with pytest.raises(KeyRingConfigError, match="mutually exclusive"):
        load_key_ring_from_env(
            {
                "ROUTER_KEY_RING_FILE": str(ring_file),
                "ROUTER_KEY_RING_ACTIVE": "v1",
                "ROUTER_KEY_RING_V1": _b64_key(1),
            }
        )


@pytest.mark.parametrize(
    "env",
    [
        {"ROUTER_KEY_RING_V1": _b64_key(1)},  # missing active
        {"ROUTER_KEY_RING_ACTIVE": "v1"},  # missing active key var
        {"ROUTER_KEY_RING_ACTIVE": "v2", "ROUTER_KEY_RING_V1": _b64_key(1)},
        {"ROUTER_KEY_RING_ACTIVE": "active", "ROUTER_KEY_RING_ACTIVE_KEY": _b64_key(1)},
        {"ROUTER_KEY_RING_ACTIVE": "v1", "ROUTER_KEY_RING_V1": "not-base64!"},
        {
            "ROUTER_KEY_RING_ACTIVE": "v1",
            "ROUTER_KEY_RING_V1": base64.b64encode(b"x" * 31).decode("ascii"),
        },
        {
            "ROUTER_KEY_RING_ACTIVE": "v1",
            "ROUTER_KEY_RING_V1": base64.b64encode(b"x" * 33).decode("ascii"),
        },
        {"ROUTER_KEY_RING_ACTIVE": "v1", "ROUTER_KEY_RING_V1": " " + _b64_key(1)},
        {"ROUTER_KEY_RING_ACTIVE": "v-1", "ROUTER_KEY_RING_V1": _b64_key(1)},
    ],
)
def test_malformed_env_key_ring_fails_closed(env: dict[str, str]) -> None:
    with pytest.raises(KeyRingConfigError):
        load_key_ring_from_env(env)


def test_malformed_file_key_ring_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    with pytest.raises(KeyRingConfigError):
        load_key_ring_from_env({"ROUTER_KEY_RING_FILE": str(missing)})

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(KeyRingConfigError):
        load_key_ring_from_env({"ROUTER_KEY_RING_FILE": str(bad_json)})

    extra_field = tmp_path / "extra.json"
    extra_field.write_text(
        json.dumps({"active": "v1", "keys": {"v1": _b64_key(1)}, "extra": 1}),
        encoding="utf-8",
    )
    with pytest.raises(KeyRingConfigError):
        load_key_ring_from_env({"ROUTER_KEY_RING_FILE": str(extra_field)})


def _record_from(
    *,
    provider: str,
    alias: str,
    schema_version: int,
    key_version_id: str,
    nonce: bytes,
    ciphertext: bytes,
) -> ProviderKeyEnvelopeRecord:
    now = datetime.now(UTC)
    return ProviderKeyEnvelopeRecord(
        provider=provider,
        alias=alias,
        schema_version=schema_version,
        key_version_id=key_version_id,
        nonce=nonce,
        ciphertext=ciphertext,
        enabled=True,
        revision=1,
        created_at=now,
        updated_at=now,
    )


def test_aead_round_trip_and_fresh_nonces() -> None:
    ring = KeyRing.from_keys(active_version="v1", keys={"v1": os.urandom(32)})
    sentinel = "sk-sentinel-test-secret-value-999"

    env1 = encrypt_provider_key(
        key_ring=ring, provider="google", alias="primary", plaintext=sentinel
    )
    env2 = encrypt_provider_key(
        key_ring=ring, provider="google", alias="primary", plaintext=sentinel
    )

    assert env1.schema_version == ENVELOPE_SCHEMA_VERSION
    assert env1.key_version_id == "v1"
    assert len(env1.nonce) == NONCE_BYTES
    assert env1.nonce != env2.nonce
    assert env1.ciphertext != env2.ciphertext
    assert sentinel.encode("utf-8") not in env1.ciphertext
    assert "<redacted>" in repr(env1)

    rec = _record_from(
        provider="google",
        alias="primary",
        schema_version=env1.schema_version,
        key_version_id=env1.key_version_id,
        nonce=env1.nonce,
        ciphertext=env1.ciphertext,
    )
    decrypted = decrypt_provider_key(key_ring=ring, envelope=rec)
    assert decrypted.get_secret_value() == sentinel


def test_aead_tampering_and_aad_mismatch_fail_closed() -> None:
    ring = KeyRing.from_keys(
        active_version="v1",
        keys={"v1": bytes([11]) * 32, "v2": bytes([22]) * 32},
    )
    env = encrypt_provider_key(
        key_ring=ring, provider="google", alias="primary", plaintext="secret-abc"
    )

    # Tampered ciphertext
    tampered_ct = bytes([env.ciphertext[0] ^ 0xFF]) + env.ciphertext[1:]
    with pytest.raises(KeyCryptoError):
        decrypt_provider_key(
            key_ring=ring,
            envelope=_record_from(
                provider="google",
                alias="primary",
                schema_version=1,
                key_version_id="v1",
                nonce=env.nonce,
                ciphertext=tampered_ct,
            ),
        )

    # Tampered nonce
    tampered_nonce = bytes([env.nonce[0] ^ 0xFF]) + env.nonce[1:]
    with pytest.raises(KeyCryptoError):
        decrypt_provider_key(
            key_ring=ring,
            envelope=_record_from(
                provider="google",
                alias="primary",
                schema_version=1,
                key_version_id="v1",
                nonce=tampered_nonce,
                ciphertext=env.ciphertext,
            ),
        )

    # Wrong provider AAD
    with pytest.raises(KeyCryptoError):
        decrypt_provider_key(
            key_ring=ring,
            envelope=_record_from(
                provider="mistral",
                alias="primary",
                schema_version=1,
                key_version_id="v1",
                nonce=env.nonce,
                ciphertext=env.ciphertext,
            ),
        )

    # Wrong alias AAD
    with pytest.raises(KeyCryptoError):
        decrypt_provider_key(
            key_ring=ring,
            envelope=_record_from(
                provider="google",
                alias="secondary",
                schema_version=1,
                key_version_id="v1",
                nonce=env.nonce,
                ciphertext=env.ciphertext,
            ),
        )

    # Wrong key_version_id AAD
    with pytest.raises(KeyCryptoError):
        decrypt_provider_key(
            key_ring=ring,
            envelope=_record_from(
                provider="google",
                alias="primary",
                schema_version=1,
                key_version_id="v2",
                nonce=env.nonce,
                ciphertext=env.ciphertext,
            ),
        )

    # Missing key version in ring
    ring_without_v1 = KeyRing.from_keys(active_version="v2", keys={"v2": bytes([22]) * 32})
    with pytest.raises(KeyCryptoError):
        decrypt_provider_key(
            key_ring=ring_without_v1,
            envelope=_record_from(
                provider="google",
                alias="primary",
                schema_version=1,
                key_version_id="v1",
                nonce=env.nonce,
                ciphertext=env.ciphertext,
            ),
        )
