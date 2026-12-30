"""Shared in-memory per-provider request pacing (M7, CONSTITUTION §6.1, ADR-0019).

For providers whose ``compliance.pooling_policy`` is ``"unknown"`` or
``"prohibited"``, Conservative Compliance Mode enforces a code-owned minimum
interval of :data:`CONSERVATIVE_MIN_REQUEST_INTERVAL_MS` that templates cannot
lower. Only an explicitly reviewed ``"permitted"`` provider may run with zero
pacing (while still honoring any positive configured interval).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from free_router.providers.templates import ProviderCompliance

__all__ = [
    "CONSERVATIVE_MIN_REQUEST_INTERVAL_MS",
    "ProviderPacer",
    "effective_min_interval_ms",
]

CONSERVATIVE_MIN_REQUEST_INTERVAL_MS = 1000
"""Code-enforced minimum request spacing for unknown/prohibited pooling policies."""


def effective_min_interval_ms(compliance: ProviderCompliance) -> int:
    """Compute the enforced minimum spacing between attempts in milliseconds."""
    if compliance.pooling_policy in ("unknown", "prohibited"):
        return max(compliance.min_request_interval_ms, CONSERVATIVE_MIN_REQUEST_INTERVAL_MS)
    return max(0, compliance.min_request_interval_ms)


class ProviderPacer:
    """Per-provider monotonic pacing owned by the application lifespan.

    Acquires only the target provider's own lock, so pacing one provider never
    blocks another provider and never holds the quota tracker lock.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_dispatch: dict[str, float] = {}

    def _lock_for(self, provider: str) -> asyncio.Lock:
        lock = self._locks.get(provider)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[provider] = lock
        return lock

    async def pace(self, provider: str, min_interval_ms: int) -> float:
        """Wait until at least ``min_interval_ms`` has elapsed since the last attempt."""
        if min_interval_ms <= 0:
            return 0.0
        interval_seconds = min_interval_ms / 1000.0
        lock = self._lock_for(provider)
        async with lock:
            now = self._clock()
            last = self._last_dispatch.get(provider)
            slept = 0.0
            if last is not None:
                wait = interval_seconds - (now - last)
                if wait > 0:
                    await self._sleep(wait)
                    slept = wait
                    now = self._clock()
            self._last_dispatch[provider] = now
            return slept
