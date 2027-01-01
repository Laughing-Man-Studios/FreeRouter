"""Dedicated advisory credential pool with LRU selection and suspension.

Completely separate from ``free_router.keys.KeyManager`` and ``SecretStore``.
Credentials are held in memory as :class:`pydantic.SecretStr` and never
appear in logs, errors, or ``__repr__`` output (ADR-0017).
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import SecretStr

__all__ = ["AdvisoryKeyPool"]


class AdvisoryKeyPool:
    """In-memory LRU pool over dedicated advisory credential aliases."""

    def __init__(self, credentials: Mapping[str, SecretStr]) -> None:
        self._credentials: dict[str, SecretStr] = dict(credentials)
        self._last_used: dict[str, int] = {}
        self._suspended: set[str] = set()
        self._sequence = 0

    def aliases(self) -> tuple[str, ...]:
        """Declared aliases in insertion order."""
        return tuple(self._credentials.keys())

    def is_suspended(self, alias: str) -> bool:
        """True when an alias was suspended after an authentication failure."""
        return alias in self._suspended

    def select(self) -> tuple[str, SecretStr] | None:
        """Select the least-recently-used non-suspended credential, or ``None``."""
        eligible = [alias for alias in self._credentials if alias not in self._suspended]
        if not eligible:
            return None
        chosen = min(eligible, key=lambda alias: (self._last_used.get(alias, -1), alias))
        return chosen, self._credentials[chosen]

    def mark_used(self, alias: str) -> None:
        """Record a successful dispatch for ``alias``."""
        if alias in self._credentials:
            self._sequence += 1
            self._last_used[alias] = self._sequence

    def suspend(self, alias: str) -> None:
        """Remove an alias from rotation after an authentication failure."""
        if alias in self._credentials:
            self._suspended.add(alias)

    def __repr__(self) -> str:
        return (
            f"AdvisoryKeyPool(aliases={list(self._credentials.keys())!r}, "
            f"suspended={sorted(self._suspended)!r})"
        )
