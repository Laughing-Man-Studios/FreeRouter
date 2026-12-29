"""Dispatch orchestration: capacity gates, retry, and key failover.

This module owns the loop between "a request arrived" and "here is a completion".
It is the first place every piece of M1's capacity machinery meets: the key
pool, the quota tracker, the cooldown manager, and the circuit breaker.

Four decisions shape it, and three of them correct something a more obvious
implementation would get wrong.

**A rate limit stops the request. It does not fail over.** On a ``429`` the
cooldown manager marks the whole ``(provider, model)`` capacity unit, and the
next loop iteration sees that and refuses to dispatch. Retry-to-a-different-key
after a rate limit is therefore impossible *structurally* rather than by a guard
someone can forget. This is the direct consequence of Issue #51: Google's limits
are per project, so a second key draws on the same exhausted bucket, and
dispatching to it would burn another request to learn nothing. CONSTITUTION §6.1
forbids retrying into a rate limit, and a bypass guard is not enforcement.

**Transient faults are the only thing retry recovers.** A 5xx or a timeout is an
upstream problem that a second attempt can genuinely fix, so those retry within
a budget. A 4xx the provider will never accept and an authentication failure
will not fix itself are terminal for the *attempt*; the loop moves on, and
exhausting it produces a distinct error rather than a retried request.

**Every dispatched attempt consumes quota, including the ones that fail.** The
request reached the provider, so it counts against the per-minute and per-day
ceilings regardless of what came back. A reservation is therefore reconciled in
every terminal path, never released on the assumption that a failed call was
free. Assuming otherwise would let a run of 5xx quietly drain a 500-per-day
budget.

**Failover is credential-only, never model.** CONSTITUTION §7.2 forbids
substituting a different model for an explicitly requested one, so the loop
holds the model fixed for its entire life. A request for a Google model that
fails does not become a Mistral request; it becomes a ``503`` or a ``502``.

The context-overload circuit breaker is consulted before dispatch, not after: a
request that is known to be too large for a degraded model is refused without
consuming a provider call, which is the point of the breaker (CONSTITUTION §8.2).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from free_router.core.exceptions import (
    CredentialUnavailableError,
    NoAvailableCapacityError,
    PersistenceUnavailableError,
    ProviderAuthError,
    ProviderDailyQuotaExhaustedError,
    ProviderRateLimitError,
    ProviderServerError,
    ProviderTimeoutError,
    ProviderValidationError,
    RetriesExhaustedError,
    RouterBaseError,
)
from free_router.core.normalization import NormalizedRequest, NormalizedResponse
from free_router.keys.errors import (
    KeyCryptoError,
    ManagedKeyDisabledError,
    ManagedKeyNotFoundError,
)
from free_router.keys.manager import KeyManager, KeyRef, KeySelection
from free_router.providers.base import ProviderRegistry, build_adapter
from free_router.providers.pacing import ProviderPacer
from free_router.providers.templates import BUILTIN_CUSTOM_PROVIDERS
from free_router.quota.breaker import ContextBreaker
from free_router.quota.cooldown import CooldownManager
from free_router.quota.estimation import estimate_input_tokens
from free_router.quota.tracker import QuotaTracker

if TYPE_CHECKING:
    from free_router.core.telemetry import TelemetryRecorder

__all__ = ["DispatchOutcome", "Dispatcher"]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """What a dispatch cost, for logging and for the milestone measurement.

    Attributes:
        response: The successful completion.
        attempts: Total dispatches made, including the successful one.
        key_aliases: The credentials used, in order. Aliases only, never material
            (CONSTITUTION §9.1).
        failovers: How many times a different credential was tried.
    """

    response: NormalizedResponse
    attempts: int
    key_aliases: tuple[str, ...]
    failovers: int


_DAILY_CAP_HINT_SECONDS = 3_600.0
"""Shortest provider retry hint treated as evidence of a daily cap.

An hour. Burst windows on these providers are per-second and per-minute, so a
hint this long is not describing one. Below it the hint says nothing about the
limit's scope and the router must not guess.
"""


def is_daily_cap(
    quota: QuotaTracker,
    provider: str,
    model_id: str,
    exc: ProviderRateLimitError,
) -> bool:
    """Decide whether a 429 was the day's budget rather than a burst.

    A free function, not a method, because the streaming path must reach the
    same verdict from the same evidence. Two copies of this rule would drift in
    the direction that matters least obviously: a burst reported as a daily cap
    tells a client to give up for the rest of a day it could still use.

    Two pieces of evidence, in order of trust:

    1. The router's own daily request window, when one is configured and
       exhausted. This is a count the router keeps itself, so it is the
       strongest claim available.
    2. The provider's retry hint, when it is at least an hour: nothing but a
       daily reset waits that long on these providers, and a per-second or
       per-minute burst window cannot produce it.

    With neither, the answer is "burst", because that is the failure the
    cooldown already handles.
    """
    if quota.daily_requests_exhausted(provider, model_id):
        return True
    return exc.retry_after is not None and exc.retry_after >= _DAILY_CAP_HINT_SECONDS


class Dispatcher:
    """Runs one request to completion against a single provider and model."""

    def __init__(
        self,
        *,
        key_manager: KeyManager,
        quota: QuotaTracker,
        cooldown: CooldownManager,
        breaker: ContextBreaker,
        http_client: httpx.AsyncClient,
        max_attempts: int = 2,
        attempt_budget_seconds: float = 10.0,
        backoff_seconds: float = 0.2,
        telemetry: TelemetryRecorder | None = None,
        provider_registry: ProviderRegistry | None = None,
        pacer: ProviderPacer | None = None,
    ) -> None:
        """Wire the dispatcher's collaborators.

        Args:
            key_manager: Credential pool and LRU selection.
            quota: Reservation cycle counters.
            cooldown: Rate-limit windows, keyed on ``(provider, model)``.
            breaker: Context-overload circuit breaker.
            http_client: Shared client passed to the adapter.
            max_attempts: Total dispatches permitted, including the first.
            attempt_budget_seconds: Wall-clock ceiling for the whole request.
            backoff_seconds: Delay before retrying a transient fault. Never
                applied to a rate limit.
            telemetry: Optional telemetry recorder. When ``None``, telemetry
                collection is disabled (default M4 behaviour).
        """
        self._keys = key_manager
        self._quota = quota
        self._cooldown = cooldown
        self._breaker = breaker
        self._http_client = http_client
        self._max_attempts = max_attempts
        self._attempt_budget = attempt_budget_seconds
        self._backoff = backoff_seconds
        self._telemetry = telemetry
        self._provider_registry = provider_registry
        self._pacer = pacer

    @property
    def quota(self) -> QuotaTracker:
        """The quota tracker. Read-only, for the persistence layer."""
        return self._quota

    @property
    def cooldown(self) -> CooldownManager:
        """The cooldown manager. Read-only, for the persistence layer."""
        return self._cooldown

    @property
    def breaker(self) -> ContextBreaker:
        """The context breaker. Read-only, for the persistence layer."""
        return self._breaker

    @property
    def key_manager(self) -> KeyManager:
        """The credential pool. Read-only, for the persistence layer."""
        return self._keys

    @property
    def telemetry(self) -> TelemetryRecorder | None:
        """The telemetry recorder, or ``None`` when telemetry is disabled."""
        return self._telemetry

    @property
    def provider_registry(self) -> ProviderRegistry | None:
        """The immutable provider registry for this snapshot."""
        return self._provider_registry

    @property
    def pacer(self) -> ProviderPacer | None:
        """The shared per-provider pacer."""
        return self._pacer

    def _observe(
        self,
        *,
        model_id: str,
        provider: str,
        exc: BaseException | None,
        response: NormalizedResponse | None,
        latency_ms: float,
        request: NormalizedRequest,
        reserved_tokens: int | None,
        actual_tokens: int | None,
        decision: dict[str, Any] | None,
        request_id: str | None = None,
    ) -> None:
        """Enqueue one terminal telemetry observation.

        No-op when telemetry is disabled. This method never raises: a telemetry
        defect must not change the response the client receives.
        """
        if self._telemetry is None:
            return
        from free_router.core.logging import current_context
        from free_router.core.telemetry import (
            Observation,
            check_structural_validity,
            classify_completion,
            structured_output_requested,
        )

        try:
            tool_requested = bool(request.tools)
            structured_requested = structured_output_requested(request.response_format)
            tool_valid, structured_valid = check_structural_validity(
                response, tool_requested, structured_requested
            )
            outcome, http_status = classify_completion(
                exc=exc,
                response=response,
                tool_requested=tool_requested,
                structured_requested=structured_requested,
            )

            resolved_request_id = request_id or current_context().get("request_id")
            self._telemetry.observe(
                Observation(
                    provider=provider,
                    model_id=model_id,
                    outcome=outcome,
                    latency_ms=latency_ms,
                    http_status=http_status,
                    tool_requested=tool_requested,
                    tool_valid=tool_valid,
                    structured_requested=structured_requested,
                    structured_valid=structured_valid,
                    reserved_tokens=reserved_tokens,
                    actual_tokens=actual_tokens,
                    decision=decision,
                    request_id=resolved_request_id
                    if isinstance(resolved_request_id, str)
                    else None,
                )
            )
        except Exception:
            logger.exception(
                "telemetry_observe_failed", extra={"event": "telemetry_observe_failed"}
            )

    async def dispatch(
        self,
        request: NormalizedRequest,
        provider: str,
        model_id: str,
        decision: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> DispatchOutcome:
        """Dispatch one request, retrying transient faults and failing over keys.

        Args:
            request: The normalised request.
            provider: The configured provider.
            model_id: The provider-native model id.

        Returns:
            A :class:`DispatchOutcome` describing the successful completion.

        Raises:
            NoAvailableCapacityError: If the model is cooling, degraded for a
                request of this size, out of quota, or has no eligible credential.
                Nothing was dispatched in that case.
            ProviderRateLimitError: If the provider rate limited and there is no
                capacity to move to.
            ProviderAuthError: If every credential was rejected.
            ProviderValidationError: If the provider rejected the payload. Never
                retried.
            RetriesExhaustedError: If attempts were made and all failed.
        """
        # The *input* estimate. The tracker adds the output assumption and
        # the safety margin; the breaker compares against this figure,
        # because a context-length refusal is about the prompt.
        estimated = estimate_input_tokens(request)
        aliases: list[str] = []
        failovers = 0
        last_error: RouterBaseError | None = None
        dispatched = False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._attempt_budget
        # Total request latency, not per-attempt latency: internal retries are
        # one client experience and therefore one observation.
        started = time.monotonic()

        try:
            for attempt in range(1, self._max_attempts + 1):
                # --- Capacity gates, before anything is sent. ---------------
                self._check_capacity(provider, model_id, estimated)

                if loop.time() >= deadline:
                    break

                selection, key = await self.select_and_resolve_key(
                    provider, model_id, last_error=last_error
                )
                aliases.append(key.alias)
                reservation = await self._quota.reserve(provider, model_id, estimated)
                if reservation is None:
                    if last_error is not None:
                        raise RetriesExhaustedError(
                            "Quota was exhausted while retrying after an upstream fault."
                        ) from last_error
                    raise NoAvailableCapacityError(f"No quota remains for model '{model_id}'.")

                logger.info(
                    "provider_dispatched",
                    extra={
                        "event": "provider_dispatched",
                        "key_alias": key.alias,
                        "selection_reason": selection.reason.value,
                        "attempt": attempt,
                    },
                )

                dispatched = True
                try:
                    if provider in BUILTIN_CUSTOM_PROVIDERS:
                        adapter = build_adapter(provider, self._http_client)
                    else:
                        adapter = build_adapter(
                            provider,
                            self._http_client,
                            registry=self._provider_registry,
                            pacer=self._pacer,
                        )
                    response = await adapter.chat_completion(request, model_id, key)
                except ProviderRateLimitError as exc:
                    # The request was sent, so its quota is spent regardless.
                    await self._quota.reconcile(reservation, None)
                    await self._cooldown.enter(
                        provider, model_id, provider_hint=exc.retry_after, reason="rate_limited"
                    )
                    # A burst and a daily cap arrive as the same 429 and demand
                    # opposite things from the client: "wait a minute" versus
                    # "come back tomorrow". Reporting both as a rate limit leaves
                    # an operator guessing which.
                    daily = is_daily_cap(self._quota, provider, model_id, exc)
                    if daily:
                        exc = ProviderDailyQuotaExhaustedError(
                            f"Model '{model_id}' has exhausted its daily request budget.",
                            retry_after=exc.retry_after,
                            provider_code=exc.provider_code,
                        )
                    last_error = exc
                    logger.info(
                        "provider_rate_limited",
                        extra={
                            "event": "provider_rate_limited",
                            "key_alias": key.alias,
                            "attempt": attempt,
                            "retry_after": exc.retry_after,
                            "limit_scope": "daily" if daily else "burst",
                        },
                    )
                    # No failover, no retry. The capacity unit is now cooling, and
                    # the next iteration's gate refuses to dispatch. See the module
                    # docstring for why a second key would learn nothing.
                    raise exc

                except ProviderAuthError as exc:
                    # The credential itself is dead. Suspend it so later requests
                    # do not walk into the same wall; the model may still be fine
                    # on a different credential.
                    await self._quota.reconcile(reservation, None)
                    await self._keys.suspend(provider, model_id, key.alias)
                    last_error = exc
                    failovers += 1
                    logger.info(
                        "credential_suspended",
                        extra={
                            "event": "credential_suspended",
                            "key_alias": key.alias,
                            "attempt": attempt,
                        },
                    )
                    continue

                except ProviderValidationError as exc:
                    # Never retried: the provider will not accept this payload,
                    # and a second attempt would fail identically. The
                    # reservation is reconciled because the call did consume
                    # quota.
                    await self._quota.reconcile(reservation, None)
                    if exc.context_length:
                        # CONSTITUTION 8.2: degrade the model for requests of
                        # this size rather than rediscovering the limit on every
                        # one of them. Recorded in OUR token estimate, not the
                        # provider's count -- different tokenizers are not
                        # comparable.
                        await self._breaker.record_failure(provider, model_id, estimated)
                        logger.info(
                            "model_degraded_for_large_context",
                            extra={
                                "event": "model_degraded_for_large_context",
                                "key_alias": key.alias,
                                "attempt": attempt,
                                "estimated_tokens": estimated,
                            },
                        )
                    last_error = exc
                    raise

                except (ProviderServerError, ProviderTimeoutError) as exc:
                    await self._quota.reconcile(reservation, None)
                    last_error = exc
                    if not exc.retryable:
                        # A defect, not overload: the same call will fail the
                        # same way, and the retry spends quota to learn nothing
                        # (A4 item 3). The provider's own signal decided this in
                        # the adapter; the dispatcher only honours it.
                        logger.info(
                            "provider_defect",
                            extra={
                                "event": "provider_defect",
                                "key_alias": key.alias,
                                "attempt": attempt,
                                "error_category": type(exc).__name__,
                                "provider_code": exc.provider_code,
                            },
                        )
                        raise
                    failovers += 1
                    logger.info(
                        "provider_transient_fault",
                        extra={
                            "event": "provider_transient_fault",
                            "key_alias": key.alias,
                            "attempt": attempt,
                            "error_category": type(exc).__name__,
                        },
                    )
                    if self._backoff and attempt < self._max_attempts:
                        await asyncio.sleep(self._backoff)
                    continue

                actual_tok = _usage_from(response)
                await self._quota.reconcile(reservation, actual_tok)
                await self._keys.mark_used(key)
                logger.info(
                    "provider_responded",
                    extra={
                        "event": "provider_responded",
                        "key_alias": key.alias,
                        "attempt": attempt,
                    },
                )
                self._observe(
                    model_id=model_id,
                    provider=provider,
                    exc=None,
                    response=response,
                    latency_ms=(time.monotonic() - started) * 1000.0,
                    request=request,
                    reserved_tokens=estimated,
                    actual_tokens=actual_tok,
                    decision=decision,
                    request_id=request_id,
                )
                return DispatchOutcome(
                    response=response,
                    attempts=attempt,
                    key_aliases=tuple(aliases),
                    failovers=failovers,
                )

            # The exit reason determines the status, and spec "Error Behaviour"
            # draws a distinction that matters: a provider fault that survived
            # its retries is reported as *that fault* (5xx -> 502, timeout ->
            # 504, auth -> 401), because the client needs to know the upstream
            # failed. `retries_exhausted` is reserved for the case where nothing
            # was ever dispatched -- the attempt budget ran out before a fault --
            # which is a 503 capacity signal.
            if last_error is not None:
                raise last_error
            raise RetriesExhaustedError(
                f"The {self._attempt_budget}s attempt budget elapsed before a dispatch "
                f"could be made for model '{model_id}'."
            )
        except BaseException as exc:
            # Exactly one terminal observation per dispatched request. Internal
            # retries and key failovers are folded into this single outcome; a
            # refusal before the first dispatch records nothing at all.
            if dispatched:
                client_aborted = isinstance(exc, (asyncio.CancelledError, GeneratorExit))
                observed = exc if client_aborted else (last_error or exc)
                self._observe(
                    model_id=model_id,
                    provider=provider,
                    exc=observed,
                    response=None,
                    latency_ms=(time.monotonic() - started) * 1000.0,
                    request=request,
                    reserved_tokens=estimated,
                    actual_tokens=None,
                    decision=decision,
                    request_id=request_id,
                )
            raise

    async def select_and_resolve_key(
        self,
        provider: str,
        model_id: str,
        *,
        last_error: RouterBaseError | None,
        stream: bool = False,
    ) -> tuple[KeySelection, KeyRef]:
        """Select an eligible slot and decrypt/resolve it on demand for dispatch."""
        local_error: RouterBaseError | None = last_error
        max_slots = max(self._keys.pool_size(provider, model_id), 1)
        for _ in range(max_slots):
            selection = await self._keys.select(provider, model_id)
            if selection.key is None:
                if local_error is not None:
                    raise local_error
                raise NoAvailableCapacityError(
                    f"No eligible credential is available for model '{model_id}'."
                )
            try:
                resolved = await self._keys.resolve_key(selection.key)
                return selection, resolved
            except (ManagedKeyDisabledError, KeyCryptoError, ManagedKeyNotFoundError) as exc:
                await self._keys.suspend(provider, model_id, selection.key.alias)
                local_error = CredentialUnavailableError(
                    f"Credential '{selection.key.alias}' for provider '{provider}' is unavailable."
                )
                extra: dict[str, object] = {
                    "event": "credential_unavailable",
                    "key_alias": selection.key.alias,
                    "error_category": type(exc).__name__,
                }
                if stream:
                    extra["stream"] = True
                logger.warning("credential_unavailable", extra=extra)
        if local_error is not None:
            raise local_error
        raise NoAvailableCapacityError(
            f"No eligible credential is available for model '{model_id}'."
        )

    def _check_capacity(self, provider: str, model_id: str, estimated_tokens: int) -> None:
        """Refuse to dispatch when no capacity is available.

        Checked once per attempt and entirely in memory, so a request that is
        refused on capacity grounds **never reaches the provider** and never
        consumes quota.

        Raises:
            NoAvailableCapacityError: If the model is cooling, degraded for a
                request this size, or out of quota.
            ProviderRateLimitError: If a rate limit is in force, so the client is
                told ``429`` rather than a generic ``503``.
        """
        if self._cooldown.persistence_degraded(provider, model_id):
            # The router knows a limit on this unit and could not record it, so
            # it cannot promise to remember it. Dispatching anyway would mean a
            # restart forgets a limit it was told about -- the overshoot
            # CONSTITUTION 8.3 exists to prevent.
            raise PersistenceUnavailableError(
                f"Model '{model_id}' cannot be served: its rate limit could not be "
                f"recorded, so the router cannot guarantee to respect it."
            )

        if self._cooldown.is_cooling(provider, model_id):
            remaining = round(self._cooldown.remaining(provider, model_id), 3)
            if remaining > 0:
                raise ProviderRateLimitError(
                    f"Model '{model_id}' is rate limited for another {remaining}s."
                )
            raise NoAvailableCapacityError(f"Model '{model_id}' has no capacity available.")

        if self._breaker.blocks(provider, model_id, estimated_tokens):
            raise NoAvailableCapacityError(
                f"Model '{model_id}' is temporarily degraded for requests of this size "
                "after a context-length rejection (CONSTITUTION 8.2)."
            )

        if not self._quota.available(provider, model_id):
            raise NoAvailableCapacityError(f"No quota remains for model '{model_id}'.")


def _usage_from(response: NormalizedResponse) -> int | None:
    """Token usage reported alongside a completion.

    The provider's figure is authoritative when it reports one, and the
    reservation is settled against it.

    ``None`` when the provider reported no usage, and that is the conservative
    direction: the estimate stands rather than capacity being released on the
    assumption it was unused. Every dispatched attempt consumes quota whether or
    not it produced output.
    """
    if response.usage is None:
        return None
    return response.usage.resolved_total()
