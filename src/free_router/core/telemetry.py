"""Telemetry collection: EWMA estimator, failure classification, and recorder.

This module is **metadata-only** (CONSTITUTION §9.1). No prompt or completion
text is accepted, stored, or logged anywhere in this file.

Design decisions:
- One ``Observation`` per dispatched request. Pre-dispatch refusals (capacity
  gates) are not recorded.
- EWMA uses exponential decay keyed on elapsed wall-clock time per metric.
- The background writer uses a bounded ``asyncio.Queue(1024)``. Overflow drops
  with a warning. Telemetry must never affect client latency or success.
- SQLite failures in the writer are caught and logged; they never propagate.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from free_router.core.config import TelemetryConfig
    from free_router.core.normalization import NormalizedResponse

__all__ = [
    "DecisionCandidateSnapshot",
    "DecisionSnapshot",
    "EstimateState",
    "Observation",
    "ObservedEstimate",
    "Outcome",
    "TelemetryRecorder",
    "TelemetryStoreProtocol",
    "check_structural_validity",
    "classify_completion",
    "classify_failure",
    "decay",
    "is_empty_completion",
    "structured_output_requested",
]

logger = logging.getLogger(__name__)

_QUEUE_CAPACITY = 1024


class Outcome(StrEnum):
    """Stable machine-readable labels for a dispatched request's outcome."""

    SUCCESS = "success"
    PROVIDER_ERROR = "provider_error"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    TRANSPORT_ERROR = "transport_error"
    INVALID_RESPONSE = "invalid_response"
    REQUEST_ERROR = "request_error"
    CLIENT_ABORTED = "client_aborted"


@dataclass(frozen=True, slots=True)
class DecisionCandidateSnapshot:
    """Scored candidate snapshot in a free routing decision."""

    model: str
    components: dict[str, float]
    score: float
    contributions: dict[str, float] | None = None
    observed: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class DecisionSnapshot:
    """Routing decision snapshot for free virtual model auto-selection."""

    weights: dict[str, float]
    candidates: list[DecisionCandidateSnapshot]
    selected: str
    requested: str | None = None
    score: float | None = None
    contributions: dict[str, float] | None = None
    estimates: dict[str, Any] | None = None
    excluded: list[dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Render JSON-serializable dictionary."""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class Observation:
    """One recorded request event. Contains **no** prompt or completion text.

    Attributes:
        provider: The provider name (``google``, ``mistral``, …).
        model_id: The router-visible model identifier.
        recorded_at: UTC timestamp when the observation completed.
        outcome: Outcome enum label for the request.
        latency_ms: Total elapsed wall-clock latency in milliseconds.
        ttfb_ms: Time to first token in milliseconds (streaming only).
        http_status: Upstream HTTP response status, if available.
        tool_requested: Whether the request requested tools.
        tool_valid: Whether tool calls were structurally valid, or None if no tools.
        structured_requested: Whether structured JSON was requested.
        structured_valid: Whether structured output was valid, or None if not requested.
        reserved_tokens: Estimated tokens reserved for quota.
        actual_tokens: Actual reconciled token count, if reported.
        decision: Decision snapshot if routed via free model.
    """

    provider: str
    model_id: str
    outcome: Outcome
    recorded_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    latency_ms: float | None = None
    ttfb_ms: float | None = None
    http_status: int | None = None
    tool_requested: bool = False
    tool_valid: bool | None = None
    structured_requested: bool = False
    structured_valid: bool | None = None
    reserved_tokens: int | None = None
    actual_tokens: int | None = None
    decision: dict[str, Any] | None = None
    request_id: str | None = None


@dataclass(frozen=True, slots=True)
class ObservedEstimate:
    """In-memory or restored EWMA estimate for one (provider, model_id) pair."""

    latency_ms: float | None = None
    ttfb_ms: float | None = None
    success_rate: float | None = None
    tool_success_rate: float | None = None
    quota_error_ratio: float | None = None
    latency_samples: int = 0
    outcome_samples: int = 0
    tool_samples: int = 0
    quota_samples: int = 0
    min_samples: int = 5

    @property
    def has_reliability(self) -> bool:
        """Whether sufficient outcome samples exist for reliability estimation."""
        return self.outcome_samples >= self.min_samples and self.success_rate is not None

    @property
    def has_latency(self) -> bool:
        """Whether sufficient latency samples exist."""
        return self.latency_samples >= self.min_samples and self.latency_ms is not None

    @property
    def has_tool_success(self) -> bool:
        """Whether sufficient tool samples exist."""
        return self.tool_samples >= self.min_samples and self.tool_success_rate is not None


def decay(previous: float, observation: float, elapsed: float, half_life: float) -> float:
    """Compute EWMA value using half-life decay formula.

    alpha = 1.0 - 0.5 ** (max(elapsed, 0.0) / half_life)
    ewma = alpha * observation + (1.0 - alpha) * previous
    """
    alpha = float(1.0 - 0.5 ** (max(elapsed, 0.0) / half_life))
    return float(alpha * observation + (1.0 - alpha) * previous)


class EstimateState:
    """Mutable per-(provider, model_id) EWMA accumulator."""

    def __init__(self) -> None:
        self.latency_ms: float | None = None
        self.ttfb_ms: float | None = None
        self.success_rate: float | None = None
        self.tool_success_rate: float | None = None
        self.quota_error_ratio: float | None = None

        self.latency_samples: int = 0
        self.outcome_samples: int = 0
        self.tool_samples: int = 0
        self.quota_samples: int = 0

        self.latency_updated_at: datetime | None = None
        self.ttfb_updated_at: datetime | None = None
        self.outcome_updated_at: datetime | None = None
        self.tool_updated_at: datetime | None = None
        self.quota_updated_at: datetime | None = None
        self.updated_at: datetime | None = None

    def update(self, obs: Observation, half_life_seconds: float) -> None:
        """Update metric EWMA values and sample counts based on observation."""
        now = obs.recorded_at
        self.updated_at = now

        # 1. Reliability (success_rate & outcome_samples)
        # Updated ONLY for {SUCCESS, PROVIDER_ERROR, TIMEOUT, TRANSPORT_ERROR, INVALID_RESPONSE}
        if obs.outcome in (
            Outcome.SUCCESS,
            Outcome.PROVIDER_ERROR,
            Outcome.TIMEOUT,
            Outcome.TRANSPORT_ERROR,
            Outcome.INVALID_RESPONSE,
        ):
            val = 1.0 if obs.outcome == Outcome.SUCCESS else 0.0
            if self.success_rate is None or self.outcome_updated_at is None:
                self.success_rate = val
            else:
                elapsed = (now - self.outcome_updated_at).total_seconds()
                self.success_rate = decay(self.success_rate, val, elapsed, half_life_seconds)
            self.outcome_samples += 1
            self.outcome_updated_at = now

        # 2. Latency (latency_ms & latency_samples)
        # Scored latency updated ONLY for {SUCCESS, INVALID_RESPONSE, TIMEOUT}
        if obs.latency_ms is not None and obs.outcome in (
            Outcome.SUCCESS,
            Outcome.INVALID_RESPONSE,
            Outcome.TIMEOUT,
        ):
            if self.latency_ms is None or self.latency_updated_at is None:
                self.latency_ms = obs.latency_ms
            else:
                elapsed = (now - self.latency_updated_at).total_seconds()
                self.latency_ms = decay(self.latency_ms, obs.latency_ms, elapsed, half_life_seconds)
            self.latency_samples += 1
            self.latency_updated_at = now

        # 3. TTFB (ttfb_ms)
        if obs.ttfb_ms is not None and obs.outcome in (
            Outcome.SUCCESS,
            Outcome.INVALID_RESPONSE,
            Outcome.TIMEOUT,
        ):
            if self.ttfb_ms is None or self.ttfb_updated_at is None:
                self.ttfb_ms = obs.ttfb_ms
            else:
                elapsed = (now - self.ttfb_updated_at).total_seconds()
                self.ttfb_ms = decay(self.ttfb_ms, obs.ttfb_ms, elapsed, half_life_seconds)
            self.ttfb_updated_at = now

        # 4. Tool-call validity (tool_success_rate & tool_samples)
        if obs.tool_valid is not None:
            tool_val = 1.0 if obs.tool_valid else 0.0
            if self.tool_success_rate is None or self.tool_updated_at is None:
                self.tool_success_rate = tool_val
            else:
                elapsed = (now - self.tool_updated_at).total_seconds()
                self.tool_success_rate = decay(
                    self.tool_success_rate, tool_val, elapsed, half_life_seconds
                )
            self.tool_samples += 1
            self.tool_updated_at = now

        # 5. Quota prediction error (quota_error_ratio & quota_samples)
        if obs.actual_tokens is not None and obs.reserved_tokens is not None:
            q_err = abs(obs.actual_tokens - obs.reserved_tokens) / max(obs.actual_tokens, 1)
            if self.quota_error_ratio is None or self.quota_updated_at is None:
                self.quota_error_ratio = q_err
            else:
                elapsed = (now - self.quota_updated_at).total_seconds()
                self.quota_error_ratio = decay(
                    self.quota_error_ratio, q_err, elapsed, half_life_seconds
                )
            self.quota_samples += 1
            self.quota_updated_at = now

    def to_observed_estimate(self, min_samples: int) -> ObservedEstimate:
        """Convert state into an immutable ObservedEstimate."""
        return ObservedEstimate(
            latency_ms=self.latency_ms,
            ttfb_ms=self.ttfb_ms,
            success_rate=self.success_rate,
            tool_success_rate=self.tool_success_rate,
            quota_error_ratio=self.quota_error_ratio,
            latency_samples=self.latency_samples,
            outcome_samples=self.outcome_samples,
            tool_samples=self.tool_samples,
            quota_samples=self.quota_samples,
            min_samples=min_samples,
        )

    def to_aggregate_row(self, provider: str, model_id: str) -> dict[str, Any]:
        """Render database row for telemetry_aggregates.

        Each metric carries its own update timestamp. They differ because an
        observation only updates the metrics it applies to; using one shared
        clock would mis-age every metric but the last one on restart.
        """
        return {
            "provider": provider,
            "model_id": model_id,
            "latency_ms": self.latency_ms,
            "ttfb_ms": self.ttfb_ms,
            "success_rate": self.success_rate,
            "tool_success_rate": self.tool_success_rate,
            "quota_error_ratio": self.quota_error_ratio,
            "latency_samples": self.latency_samples,
            "outcome_samples": self.outcome_samples,
            "tool_samples": self.tool_samples,
            "quota_samples": self.quota_samples,
            "latency_updated_at": _isoformat(self.latency_updated_at),
            "ttfb_updated_at": _isoformat(self.ttfb_updated_at),
            "outcome_updated_at": _isoformat(self.outcome_updated_at),
            "tool_updated_at": _isoformat(self.tool_updated_at),
            "quota_updated_at": _isoformat(self.quota_updated_at),
            "updated_at": _isoformat(self.updated_at or datetime.now(UTC)),
        }

    @classmethod
    def from_aggregate_row(cls, row: dict[str, Any]) -> EstimateState:
        """Hydrate in-memory state from restored aggregate row.

        Raises:
            ValueError: If a numeric field is not a finite number. The recorder
                skips such a row rather than trusting a value it cannot use.
        """
        state = cls()
        state.latency_ms = _restore_number(row.get("latency_ms"), "latency_ms")
        state.ttfb_ms = _restore_number(row.get("ttfb_ms"), "ttfb_ms")
        state.success_rate = _restore_number(row.get("success_rate"), "success_rate")
        state.tool_success_rate = _restore_number(row.get("tool_success_rate"), "tool_success_rate")
        state.quota_error_ratio = _restore_number(row.get("quota_error_ratio"), "quota_error_ratio")
        state.latency_samples = _restore_count(row.get("latency_samples"), "latency_samples")
        state.outcome_samples = _restore_count(row.get("outcome_samples"), "outcome_samples")
        state.tool_samples = _restore_count(row.get("tool_samples"), "tool_samples")
        state.quota_samples = _restore_count(row.get("quota_samples"), "quota_samples")

        # Older rows (or hand-written fixtures) may predate the per-metric
        # timestamps. Falling back to the shared ``updated_at`` is the best
        # available approximation and is strictly better than treating the
        # metric as fresh.
        fallback = _parse_timestamp(row.get("updated_at"))
        state.updated_at = fallback
        state.latency_updated_at = _parse_timestamp(row.get("latency_updated_at")) or fallback
        state.ttfb_updated_at = _parse_timestamp(row.get("ttfb_updated_at")) or fallback
        state.outcome_updated_at = _parse_timestamp(row.get("outcome_updated_at")) or fallback
        state.tool_updated_at = _parse_timestamp(row.get("tool_updated_at")) or fallback
        state.quota_updated_at = _parse_timestamp(row.get("quota_updated_at")) or fallback
        return state


def _isoformat(value: datetime | None) -> str | None:
    """Render a timestamp for SQLite, or ``None`` when the metric is unseeded."""
    return value.isoformat() if value is not None else None


def _restore_number(value: object, field: str) -> float | None:
    """Coerce a stored metric to a finite float, refusing an unusable value."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"aggregate field '{field}' is not numeric")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"aggregate field '{field}' is not finite")
    return number


def _restore_count(value: object, field: str) -> int:
    """Coerce a stored sample count to a non-negative int."""
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"aggregate field '{field}' is not a non-negative integer")
    return value


def _parse_timestamp(value: object) -> datetime | None:
    """Parse a stored ISO-8601 timestamp, tolerating a missing or malformed value."""
    if value is None:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def classify_failure(exc: BaseException) -> tuple[Outcome, int | None]:
    """Map an exception to (Outcome, http_status)."""
    import httpx

    from free_router.core.exceptions import (
        ProviderAuthError,
        ProviderDailyQuotaExhaustedError,
        ProviderRateLimitError,
        ProviderServerError,
        ProviderTimeoutError,
        ProviderValidationError,
        RetriesExhaustedError,
        RouterBaseError,
    )

    if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
        return Outcome.CLIENT_ABORTED, None

    if isinstance(exc, RetriesExhaustedError) and isinstance(exc.__cause__, RouterBaseError):
        exc = exc.__cause__

    if isinstance(exc, (ProviderDailyQuotaExhaustedError, ProviderRateLimitError)):
        status = getattr(exc, "http_status", None) or 429
        return Outcome.RATE_LIMITED, status

    if isinstance(exc, ProviderTimeoutError):
        status = getattr(exc, "http_status", None)
        return Outcome.TIMEOUT, status

    if isinstance(exc, (ProviderAuthError, ProviderValidationError)):
        status = getattr(exc, "http_status", None) or (
            401 if isinstance(exc, ProviderAuthError) else 400
        )
        return Outcome.REQUEST_ERROR, status

    if isinstance(exc, ProviderServerError):
        failure_kind = getattr(exc, "failure_kind", None)
        status = getattr(exc, "http_status", None)
        if failure_kind == "transport_error" or isinstance(exc.__cause__, httpx.HTTPError):
            return Outcome.TRANSPORT_ERROR, None
        if failure_kind == "invalid_response":
            return Outcome.INVALID_RESPONSE, status
        return Outcome.PROVIDER_ERROR, status or 502

    return Outcome.PROVIDER_ERROR, None


def structured_output_requested(response_format: dict[str, Any] | None) -> bool:
    """Whether the request asked for a JSON-shaped response.

    ``{"type": "text"}`` is an explicit *non*-JSON constraint, so it must not be
    validated as JSON. Only the two JSON response-format types are checked.
    """
    if not isinstance(response_format, dict):
        return False
    return response_format.get("type") in ("json_object", "json_schema")


def is_empty_completion(response: NormalizedResponse | None) -> bool:
    """Whether a structurally complete-looking response carries neither text nor a call."""
    if response is None:
        return False
    if response.tool_calls:
        return False
    return not (response.content or "").strip()


def check_structural_validity(
    response: NormalizedResponse | None,
    tool_requested: bool,
    structured_requested: bool,
) -> tuple[bool | None, bool | None]:
    """Check structural validity of tool calls and structured JSON output.

    A missing response means there is nothing to judge: the request outcome is
    already a failure, so ``None`` is returned rather than a spurious ``False``
    that would pollute the diagnostic tool/structured rates.

    Returns:
        (tool_valid, structured_valid) where each is True, False, or None (if not applicable).
    """
    if response is None:
        return None, None

    tool_valid = None
    if tool_requested:
        if response.tool_calls:
            valid = True
            for tc in response.tool_calls:
                fn = tc.function
                if not isinstance(fn, dict) or not fn.get("name"):
                    valid = False
                    break
                raw_args = fn.get("arguments")
                # An empty argument string is a valid no-argument call. Only a
                # non-empty payload has to parse as JSON.
                if raw_args is not None and raw_args.strip():
                    try:
                        json.loads(raw_args)
                    except (ValueError, TypeError):
                        valid = False
                        break
            tool_valid = valid
        else:
            # Text instead of a tool call is a valid completion; an empty one is not.
            tool_valid = not is_empty_completion(response)

    struct_valid = None
    if structured_requested:
        if response.content is not None and response.content.strip():
            try:
                json.loads(response.content)
                struct_valid = True
            except (ValueError, TypeError):
                struct_valid = False
        else:
            struct_valid = False

    return tool_valid, struct_valid


def classify_completion(
    *,
    exc: BaseException | None,
    response: NormalizedResponse | None,
    tool_requested: bool,
    structured_requested: bool,
) -> tuple[Outcome, int | None]:
    """Classify a terminal dispatched request.

    A failure is classified from its exception. A returned completion is
    ``success`` only when it is structurally usable; an empty completion, an
    unparseable tool call or invalid JSON for a requested schema is
    ``invalid_response`` even though the provider returned HTTP 200.

    A stream that ends without a terminal event is handled by the streaming
    path, which passes that fact in as an exception-like invalidity.
    """
    if exc is not None:
        return classify_failure(exc)

    tool_valid, struct_valid = check_structural_validity(
        response, tool_requested, structured_requested
    )
    if is_empty_completion(response):
        return Outcome.INVALID_RESPONSE, 200
    if tool_requested and tool_valid is False:
        return Outcome.INVALID_RESPONSE, 200
    if structured_requested and struct_valid is False:
        return Outcome.INVALID_RESPONSE, 200
    return Outcome.SUCCESS, 200


class TelemetryStoreProtocol(Protocol):
    """Protocol for telemetry persistence stores."""

    async def write_observation(
        self, obs: Observation, aggregate_row: dict[str, Any] | None
    ) -> None: ...

    async def record_observation(self, obs: Observation) -> None: ...

    async def upsert_aggregate(self, row: dict[str, Any]) -> None: ...

    async def load_aggregates(self) -> list[dict[str, Any]]: ...

    async def prune_observations(self) -> int: ...


class TelemetryRecorder:
    """Accepts observations, synchronously updates in-memory EWMA state, and persists to SQLite."""

    def __init__(
        self,
        store: TelemetryStoreProtocol,
        config: TelemetryConfig,
        *,
        prune_interval_seconds: float = 3_600.0,
    ) -> None:
        self._store = store
        self._config = config
        self._states: dict[tuple[str, str], EstimateState] = {}
        self._queue: asyncio.Queue[Observation] = asyncio.Queue(maxsize=_QUEUE_CAPACITY)
        self._writer_task: asyncio.Task[None] | None = None
        self._maintenance_task: asyncio.Task[None] | None = None
        self._prune_interval_seconds = prune_interval_seconds

        self._dropped_observations = 0
        self._drop_warned = False
        self._write_failing = False

    @property
    def dropped_observations(self) -> int:
        """How many observations were discarded because the queue was full."""
        return self._dropped_observations

    def start(self) -> None:
        """Start the background writer and retention tasks."""
        if self._writer_task is None:
            self._writer_task = asyncio.create_task(self._writer_loop(), name="telemetry_writer")
        if self._maintenance_task is None:
            self._maintenance_task = asyncio.create_task(
                self._maintenance_loop(), name="telemetry_maintenance"
            )

    async def restore(self) -> None:
        """Restore aggregate states from durable store and enforce retention at startup."""
        try:
            rows = await self._store.load_aggregates()
        except Exception:
            logger.exception("telemetry_aggregates_restore_failed")
            rows = []

        restored = 0
        for row in rows:
            try:
                provider = str(row["provider"])
                model_id = str(row["model_id"])
                self._states[(provider, model_id)] = EstimateState.from_aggregate_row(row)
                restored += 1
            except Exception:
                logger.warning(
                    "telemetry_aggregate_row_skipped",
                    extra={
                        "event": "telemetry_aggregate_row_skipped",
                        "provider": str(row.get("provider")),
                        "model": str(row.get("model_id")),
                    },
                )
        logger.info(
            "telemetry_aggregates_restored: %s",
            restored,
            extra={"event": "telemetry_aggregates_restored"},
        )

        # Retention runs before the listener accepts traffic, so a long-neglected
        # database does not grow further while the next interval elapses.
        await self._prune_safely()

    async def close(self) -> None:
        """Drain the queue with a bound, then stop the background tasks."""
        if self._writer_task is not None:
            try:
                await asyncio.wait_for(self._queue.join(), timeout=5.0)
            except TimeoutError:
                logger.warning(
                    "telemetry_shutdown_drain_timeout",
                    extra={"event": "telemetry_shutdown_drain_timeout"},
                )
        for task in (self._writer_task, self._maintenance_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._writer_task = None
        self._maintenance_task = None

    def observe(self, obs: Observation) -> None:
        """Record an observation in memory and enqueue for persistence.

        This method must never raise: telemetry is diagnostic and must not be
        able to change a response status, body or selection.
        """
        try:
            key = (obs.provider, obs.model_id)
            state = self._states.get(key)
            if state is None:
                state = EstimateState()
                self._states[key] = state
            state.update(obs, self._config.half_life_seconds)
        except Exception:
            logger.exception("telemetry_update_failed", extra={"event": "telemetry_update_failed"})

        try:
            self._queue.put_nowait(obs)
        except asyncio.QueueFull:
            self._dropped_observations += 1
            if not self._drop_warned:
                self._drop_warned = True
                logger.warning(
                    "telemetry_queue_overflow",
                    extra={"event": "telemetry_queue_overflow"},
                )

    def estimates_for(self, provider: str, model_id: str) -> ObservedEstimate | None:
        """Return observed estimate for provider/model_id, or None if no state."""
        state = self._states.get((provider, model_id))
        if state is None:
            return None
        return state.to_observed_estimate(self._config.min_samples)

    async def _prune_safely(self) -> int:
        """Run retention, warning rather than raising when the delete fails."""
        try:
            deleted = await self._store.prune_observations()
        except Exception:
            logger.warning(
                "telemetry_retention_failed",
                extra={"event": "telemetry_retention_failed"},
                exc_info=True,
            )
            return 0
        if deleted:
            logger.info(
                "telemetry_retention_pruned: %s",
                deleted,
                extra={"event": "telemetry_retention_pruned"},
            )
        return deleted

    async def _maintenance_loop(self) -> None:
        """Enforce retention periodically for as long as the recorder is running."""
        while True:
            try:
                await asyncio.sleep(self._prune_interval_seconds)
            except asyncio.CancelledError:
                return
            await self._prune_safely()

    async def _writer_loop(self) -> None:
        """Drain queue, writing each observation and its aggregate atomically."""
        while True:
            try:
                obs = await self._queue.get()
            except asyncio.CancelledError:
                break
            try:
                state = self._states.get((obs.provider, obs.model_id))
                row = state.to_aggregate_row(obs.provider, obs.model_id) if state else None
                await self._store.write_observation(obs, row)
            except Exception:
                # Log once per transition, not once per observation: a persistent
                # SQLite fault would otherwise drown the log in identical lines.
                if not self._write_failing:
                    self._write_failing = True
                    logger.warning(
                        "telemetry_write_failed",
                        extra={"event": "telemetry_write_failed"},
                        exc_info=True,
                    )
            else:
                if self._write_failing:
                    self._write_failing = False
                    logger.info(
                        "telemetry_write_recovered",
                        extra={"event": "telemetry_write_recovered"},
                    )
            finally:
                self._queue.task_done()
