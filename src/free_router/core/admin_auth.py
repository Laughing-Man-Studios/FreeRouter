"""Runtime Admin API bearer credential loading and constant-time verification."""

from __future__ import annotations

import hmac
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from free_router.core.config import ConfigError

__all__ = [
    "ADMIN_TOKEN_ENV",
    "ADMIN_TOKEN_FILE_ENV",
    "AdminCredential",
    "load_admin_credential_from_env",
]

ADMIN_TOKEN_ENV = "ROUTER_ADMIN_TOKEN"
ADMIN_TOKEN_FILE_ENV = "ROUTER_ADMIN_TOKEN_FILE"


@dataclass(frozen=True, slots=True)
class AdminCredential:
    """In-memory Admin API bearer token with constant-time verification."""

    _token_bytes: bytes = field(repr=False)
    source: Literal["env", "file"]

    def verify(self, candidate: str) -> bool:
        """Return ``True`` when ``candidate`` matches the configured token."""
        if not candidate:
            return False
        return hmac.compare_digest(self._token_bytes, candidate.encode("utf-8"))

    def __repr__(self) -> str:
        return f"AdminCredential(source={self.source!r}, token=<redacted>)"

    def __str__(self) -> str:
        return self.__repr__()


def _validate_token_text(raw: str, *, label: str) -> bytes:
    if not raw or not raw.strip():
        raise ConfigError(f"{label} must not be empty or whitespace-only.")
    if "\x00" in raw or "\r" in raw or "\n" in raw:
        raise ConfigError(f"{label} must not contain newline or NUL characters.")
    if raw != raw.strip():
        raise ConfigError(f"{label} must not contain leading or trailing whitespace.")
    return raw.encode("utf-8")


def load_admin_credential_from_env(
    environ: Mapping[str, str] | None = None,
) -> AdminCredential | None:
    """Load the Admin API bearer credential from environment or mounted file.

    Returns ``None`` when neither variable is configured so the OpenAI-compatible
    request plane and ``/health`` can continue operating while ``/admin/v1/*``
    fails closed with ``503``. Raises :class:`ConfigError` if both variables are
    set or if the configured value/file is empty, unreadable, or malformed.
    """
    env = os.environ if environ is None else environ
    has_env = ADMIN_TOKEN_ENV in env
    has_file = ADMIN_TOKEN_FILE_ENV in env

    if not has_env and not has_file:
        return None

    if has_env and has_file:
        raise ConfigError(f"{ADMIN_TOKEN_ENV} and {ADMIN_TOKEN_FILE_ENV} are mutually exclusive.")

    if has_env:
        token_bytes = _validate_token_text(env[ADMIN_TOKEN_ENV], label=ADMIN_TOKEN_ENV)
        return AdminCredential(_token_bytes=token_bytes, source="env")

    raw_path = env[ADMIN_TOKEN_FILE_ENV].strip()
    if not raw_path:
        raise ConfigError(f"{ADMIN_TOKEN_FILE_ENV} must not be empty.")
    path = Path(raw_path)
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Unable to read {ADMIN_TOKEN_FILE_ENV} '{path}': {exc}") from exc

    # Allow a single trailing newline on mounted secret files (e.g. Docker secrets).
    if content.endswith("\r\n"):
        content = content[:-2]
    elif content.endswith("\n"):
        content = content[:-1]

    token_bytes = _validate_token_text(content, label=ADMIN_TOKEN_FILE_ENV)
    return AdminCredential(_token_bytes=token_bytes, source="file")
