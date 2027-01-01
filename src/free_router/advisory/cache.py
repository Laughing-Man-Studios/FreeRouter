"""Bounded, hash-only, monotonic-TTL signal cache (M8, spec §5, ADR-0017).

Stores only validated numeric signals, model metadata, and timestamps keyed by
a SHA-256 digest of the canonical combined excerpt, question-set version and
content, provider, and ordered model chain. Raw excerpt text is never stored.
Eviction is deterministic FIFO: expired entries are purged first, then the
oldest inserted entry. Hits never move an entry or refresh its TTL.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence

from pydantic import BaseModel, ConfigDict

from free_router.advisory.minimization import MinimizedExcerpt
from free_router.advisory.types import (
    DecisionQuestion,
    DecisionResponse,
    FallbackTrigger,
    QuestionAnswer,
)

__all__ = [
    "AdvisorySignalCache",
    "CachedSignalEntry",
    "compute_cache_key",
]


class CachedSignalEntry(BaseModel):
    """Content-free cached decision signals and metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    answers: tuple[QuestionAnswer, ...]
    model_version: str
    model_used: str
    quota_fallback_used: bool
    fallback_trigger: FallbackTrigger | None = None
    created_monotonic: float
    expires_monotonic: float
    created_wall: float


def compute_cache_key(
    *,
    excerpt: MinimizedExcerpt,
    question_set_version: str,
    questions: Sequence[DecisionQuestion],
    provider: str,
    model_chain: Sequence[str],
) -> str:
    """Compute a SHA-256 hex key without retaining the raw excerpt."""
    payload = {
        "excerpt": excerpt.canonical_for_cache(),
        "question_set_version": question_set_version,
        "questions": [
            {"id": q.id, "prompt": q.prompt, "options": list(q.options)} for q in questions
        ],
        "provider": provider,
        "model_chain": list(model_chain),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class AdvisorySignalCache:
    """Process-local FIFO bounded TTL cache keyed strictly by SHA-256 hex digest."""

    def __init__(
        self,
        *,
        ttl_seconds: float,
        max_entries: int,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be a finite positive number.")
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1.")
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._wall_clock = wall_clock
        self._entries: OrderedDict[str, CachedSignalEntry] = OrderedDict()

    def _is_expired(self, entry: CachedSignalEntry, now: float) -> bool:
        # Monotonic-only expiry prevents wall-clock jumps from extending TTL.
        # Guarding against now < created_monotonic also expires if a clock jumps backward.
        return now >= entry.expires_monotonic or now < entry.created_monotonic

    def _purge_expired(self, now: float) -> None:
        expired_keys = [key for key, entry in self._entries.items() if self._is_expired(entry, now)]
        for key in expired_keys:
            del self._entries[key]

    def get(self, key: str) -> CachedSignalEntry | None:
        """Return a valid cached entry or ``None`` (never moves or refreshes on hit)."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        now = self._clock()
        if self._is_expired(entry, now):
            del self._entries[key]
            return None
        return entry

    def put(
        self,
        key: str,
        *,
        response: DecisionResponse,
        model_used: str,
        quota_fallback_used: bool,
        fallback_trigger: FallbackTrigger | None = None,
    ) -> CachedSignalEntry:
        """Insert a validated signal entry, evicting expired then oldest entries."""
        now = self._clock()
        self._purge_expired(now)

        if key in self._entries:
            del self._entries[key]

        while len(self._entries) >= self._max_entries:
            self._entries.popitem(last=False)

        entry = CachedSignalEntry(
            answers=response.answers,
            model_version=response.model_version,
            model_used=model_used,
            quota_fallback_used=quota_fallback_used,
            fallback_trigger=fallback_trigger,
            created_monotonic=now,
            expires_monotonic=now + self._ttl_seconds,
            created_wall=self._wall_clock(),
        )
        self._entries[key] = entry
        return entry

    def clear(self) -> None:
        """Remove all cached entries."""
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)

    def __repr__(self) -> str:
        return (
            f"AdvisorySignalCache(size={len(self._entries)}, "
            f"max_entries={self._max_entries}, ttl_seconds={self._ttl_seconds})"
        )
