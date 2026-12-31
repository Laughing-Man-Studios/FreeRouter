"""Simple process-local circuit breaker for the advisory utility resource.

Transitions:
- ``closed`` -> ``open`` after ``failure_threshold`` consecutive failures.
- ``open`` -> ``half_open`` once ``cooldown_seconds`` elapses (one probe).
- ``half_open`` -> ``closed`` on probe success; ``open`` on probe failure.
"""

from __future__ import annotations

import time
from collections.abc import Callable

__all__ = ["AdvisoryCircuitBreaker"]


class AdvisoryCircuitBreaker:
    """Process-local consecutive-failure breaker with single half-open probe."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if cooldown_seconds <= 0:
            raise ValueError("cooldown_seconds must be > 0")
        self._threshold = failure_threshold
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._consecutive_failures = 0
        self._opened_until: float | None = None
        self._half_open_in_flight = False

    @property
    def is_open(self) -> bool:
        """True while the breaker is open and still inside its cooldown window."""
        if self._opened_until is None:
            return False
        return self._clock() < self._opened_until

    def allow(self) -> bool:
        """Return True if an outbound advisory attempt is permitted right now."""
        if self._opened_until is None:
            return True
        now = self._clock()
        if now < self._opened_until:
            return False
        if self._half_open_in_flight:
            return False
        self._half_open_in_flight = True
        return True

    def release_probe(self) -> None:
        """Release an unused half-open probe slot without recording a fault."""
        self._half_open_in_flight = False

    def record_success(self) -> None:
        """Close the breaker and clear consecutive failure count."""
        self._consecutive_failures = 0
        self._opened_until = None
        self._half_open_in_flight = False

    def record_failure(self) -> bool:
        """Record a non-quota failure; return True if this call opened the breaker."""
        self._consecutive_failures += 1
        was_half_open = self._half_open_in_flight
        self._half_open_in_flight = False
        if was_half_open or self._consecutive_failures >= self._threshold:
            self._opened_until = self._clock() + self._cooldown_seconds
            return True
        return False
