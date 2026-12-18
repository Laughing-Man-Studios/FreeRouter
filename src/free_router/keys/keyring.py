"""Runtime master key-ring configuration and validation (ADR-0015, Issue #28)."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from free_router.keys.errors import KeyRingConfigError

__all__ = [
    "KEY_RING_ACTIVE_ENV",
    "KEY_RING_FILE_ENV",
    "KEY_RING_VAR_PREFIX",
    "KEY_VERSION_ID_PATTERN",
    "MASTER_KEY_BYTES",
    "KeyRing",
    "load_key_ring_from_env",
    "validate_version_id",
]

KEY_RING_ACTIVE_ENV = "ROUTER_KEY_RING_ACTIVE"
KEY_RING_FILE_ENV = "ROUTER_KEY_RING_FILE"
KEY_RING_VAR_PREFIX = "ROUTER_KEY_RING_"
KEY_VERSION_ID_PATTERN = re.compile(r"^[a-z0-9_]+$")
_RESERVED_VERSION_IDS = frozenset({"active", "file"})
MASTER_KEY_BYTES = 32


def validate_version_id(version_id: str, *, source: str) -> str:
    if (
        not isinstance(version_id, str)
        or not KEY_VERSION_ID_PATTERN.match(version_id)
        or version_id in _RESERVED_VERSION_IDS
    ):
        raise KeyRingConfigError(
            f"Invalid key-version id '{version_id}' in {source}. "
            "Version ids must match ^[a-z0-9_]+$ and cannot be 'active' or 'file'."
        )
    return version_id


def _decode_master_key(raw_value: object, *, label: str) -> bytes:
    if not isinstance(raw_value, str) or not raw_value:
        raise KeyRingConfigError(f"Master key for {label} must be a non-empty base64 string.")
    if not raw_value.isascii() or any(ch.isspace() for ch in raw_value):
        raise KeyRingConfigError(
            f"Master key for {label} must be standard base64 without whitespace."
        )
    try:
        decoded = base64.b64decode(raw_value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise KeyRingConfigError(f"Master key for {label} is not valid standard base64.") from exc
    if len(decoded) != MASTER_KEY_BYTES:
        raise KeyRingConfigError(
            f"Master key for {label} must decode to exactly {MASTER_KEY_BYTES} bytes "
            f"(got {len(decoded)})."
        )
    return decoded


@dataclass(frozen=True, slots=True)
class KeyRing:
    """Immutable in-memory master key ring for AES-256-GCM envelope encryption."""

    active_version: str | None
    _keys: Mapping[str, bytes]

    def __post_init__(self) -> None:
        normalized: dict[str, bytes] = {}
        for version_id, key_bytes in self._keys.items():
            validate_version_id(version_id, source="KeyRing")
            if not isinstance(key_bytes, bytes) or len(key_bytes) != MASTER_KEY_BYTES:
                raise KeyRingConfigError(
                    f"Key version '{version_id}' must be exactly {MASTER_KEY_BYTES} bytes."
                )
            normalized[version_id] = key_bytes
        if self.active_version is not None:
            validate_version_id(self.active_version, source="KeyRing.active_version")
            if self.active_version not in normalized:
                raise KeyRingConfigError(
                    f"Active key version '{self.active_version}' is not present in the key ring."
                )
        object.__setattr__(self, "_keys", MappingProxyType(normalized))

    @classmethod
    def empty(cls) -> KeyRing:
        """Return an unconfigured empty key ring."""
        return cls(active_version=None, _keys={})

    @classmethod
    def from_keys(cls, *, active_version: str, keys: Mapping[str, bytes]) -> KeyRing:
        """Construct a validated key ring from raw 32-byte keys."""
        return cls(active_version=active_version, _keys=dict(keys))

    @property
    def is_empty(self) -> bool:
        """True when no master key versions are configured."""
        return self.active_version is None and not self._keys

    @property
    def versions(self) -> tuple[str, ...]:
        """Configured key-version ids in sorted order."""
        return tuple(sorted(self._keys))

    def __contains__(self, version_id: object) -> bool:
        return isinstance(version_id, str) and version_id in self._keys

    def get(self, version_id: str) -> bytes | None:
        """Return the 32-byte key for ``version_id``, or ``None`` if absent."""
        return self._keys.get(version_id)

    def active_key(self) -> tuple[str, bytes]:
        """Return ``(active_version, key_bytes)`` or raise :class:`KeyRingConfigError`."""
        if self.active_version is None:
            raise KeyRingConfigError(
                "No active encryption key version is configured. Set ROUTER_KEY_RING_ACTIVE "
                "and ROUTER_KEY_RING_<VERSION>, or ROUTER_KEY_RING_FILE."
            )
        key_bytes = self._keys.get(self.active_version)
        if key_bytes is None:
            raise KeyRingConfigError(
                f"Active key version '{self.active_version}' is missing from the key ring."
            )
        return self.active_version, key_bytes

    def __repr__(self) -> str:
        return f"KeyRing(active_version={self.active_version!r}, versions={self.versions!r})"

    def __str__(self) -> str:
        return self.__repr__()


def load_key_ring_from_env(environ: Mapping[str, str] | None = None) -> KeyRing:
    """Load and validate the runtime key ring from ``os.environ`` or a mapping.

    Supports either:
    - ``ROUTER_KEY_RING_FILE`` pointing to a JSON file ``{"active": "...", "keys": {...}}``
    - ``ROUTER_KEY_RING_ACTIVE`` + ``ROUTER_KEY_RING_<VERSION>`` variables

    The two forms are mutually exclusive. Returns :meth:`KeyRing.empty` when no
    key-ring variable is present.
    """
    env = os.environ if environ is None else environ
    file_configured = KEY_RING_FILE_ENV in env
    env_ring_vars = sorted(
        k for k in env if k.startswith(KEY_RING_VAR_PREFIX) and k != KEY_RING_FILE_ENV
    )

    if not file_configured and not env_ring_vars:
        return KeyRing.empty()

    if file_configured and env_ring_vars:
        raise KeyRingConfigError(
            f"{KEY_RING_FILE_ENV} and {KEY_RING_ACTIVE_ENV}/{KEY_RING_VAR_PREFIX}<VERSION> "
            "are mutually exclusive."
        )

    if file_configured:
        return _load_from_file(env[KEY_RING_FILE_ENV])

    return _load_from_vars(env, env_ring_vars)


def _load_from_file(raw_path: str) -> KeyRing:
    path_str = raw_path.strip()
    if not path_str:
        raise KeyRingConfigError(f"{KEY_RING_FILE_ENV} must not be empty.")
    path = Path(path_str)
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise KeyRingConfigError(f"Unable to read {KEY_RING_FILE_ENV} '{path}': {exc}") from exc

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise KeyRingConfigError(f"{KEY_RING_FILE_ENV} '{path}' is not valid JSON.") from exc

    if not isinstance(payload, dict):
        raise KeyRingConfigError(f"{KEY_RING_FILE_ENV} '{path}' must contain a JSON object.")

    expected_keys = {"active", "keys"}
    if set(payload.keys()) != expected_keys:
        raise KeyRingConfigError(
            f"{KEY_RING_FILE_ENV} '{path}' must contain exactly 'active' and 'keys' fields."
        )

    active = payload.get("active")
    if not isinstance(active, str) or not active:
        raise KeyRingConfigError(f"{KEY_RING_FILE_ENV} '{path}' 'active' must be a string.")
    validate_version_id(active, source=KEY_RING_FILE_ENV)

    raw_keys = payload.get("keys")
    if not isinstance(raw_keys, dict) or not raw_keys:
        raise KeyRingConfigError(f"{KEY_RING_FILE_ENV} '{path}' 'keys' must be a non-empty object.")

    decoded: dict[str, bytes] = {}
    for ver, b64 in raw_keys.items():
        if not isinstance(ver, str):
            raise KeyRingConfigError(f"{KEY_RING_FILE_ENV} '{path}' key version must be a string.")
        validate_version_id(ver, source=KEY_RING_FILE_ENV)
        decoded[ver] = _decode_master_key(b64, label=f"{KEY_RING_FILE_ENV}:{ver}")

    if active not in decoded:
        raise KeyRingConfigError(
            f"{KEY_RING_FILE_ENV} '{path}' active version '{active}' is not in 'keys'."
        )
    return KeyRing.from_keys(active_version=active, keys=decoded)


def _load_from_vars(env: Mapping[str, str], env_ring_vars: list[str]) -> KeyRing:
    active_raw = env.get(KEY_RING_ACTIVE_ENV)
    if active_raw is None or not active_raw.strip():
        raise KeyRingConfigError(
            f"{KEY_RING_ACTIVE_ENV} is required when {KEY_RING_VAR_PREFIX}* variables are set."
        )
    active = validate_version_id(active_raw.strip(), source=KEY_RING_ACTIVE_ENV)

    decoded: dict[str, bytes] = {}
    for var_name in env_ring_vars:
        if var_name == KEY_RING_ACTIVE_ENV:
            continue
        suffix = var_name.removeprefix(KEY_RING_VAR_PREFIX)
        if not suffix or not re.fullmatch(r"[A-Z0-9_]+", suffix):
            raise KeyRingConfigError(
                f"Environment variable '{var_name}' has an invalid key-version suffix."
            )
        version_id = validate_version_id(suffix.lower(), source=var_name)
        decoded[version_id] = _decode_master_key(env[var_name], label=var_name)

    if active not in decoded:
        expected_var = f"{KEY_RING_VAR_PREFIX}{active.upper()}"
        raise KeyRingConfigError(
            f"Active key version '{active}' requires environment variable {expected_var}."
        )
    return KeyRing.from_keys(active_version=active, keys=decoded)
