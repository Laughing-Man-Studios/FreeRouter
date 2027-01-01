"""Isolated advisory utility resource and strict $0 controls (ADR-0017).

Owns its own dedicated credential pool, project-scoped quota tracker (under
the reserved ``"advisory"`` namespace), process-local cooldown, simple circuit
breaker, and fail-closed non-free-tier latch.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import SecretStr

from free_router.advisory.breaker import AdvisoryCircuitBreaker
from free_router.advisory.client import DecisionModelClient
from free_router.advisory.keys import AdvisoryKeyPool
from free_router.advisory.types import (
    AdvisorySkipReason,
    DecisionAuthError,
    DecisionInvalidResponseError,
    DecisionNonFreeTierError,
    DecisionProviderError,
    DecisionQuestion,
    DecisionQuotaExhaustedError,
    DecisionRequest,
    DecisionTimeoutError,
    FallbackTrigger,
    UtilityCallResult,
)
from free_router.core.config import AdvisoryConfig
from free_router.quota.cooldown import CooldownManager
from free_router.quota.dimensions import QuotaDimension
from free_router.quota.tracker import ADVISORY_QUOTA_NAMESPACE, QuotaTracker, Reservation

__all__ = [
    "AdvisoryUtilityResource",
    "advisory_bucket_key",
    "advisory_shared_bucket_key",
]

_CHARS_PER_TOKEN = 4


def advisory_bucket_key(provider: str, model: str) -> tuple[str, str]:
    """Reserved ``quota_windows`` key for one decision model."""
    return (ADVISORY_QUOTA_NAMESPACE, f"{provider}:{model}")


def advisory_shared_bucket_key(provider: str) -> tuple[str, str]:
    """Reserved ``quota_windows`` key for provider-verified shared dimensions."""
    return (ADVISORY_QUOTA_NAMESPACE, f"{provider}:__shared__")


def _estimate_input_tokens(input_text: str, questions: Sequence[DecisionQuestion]) -> int:
    total_chars = len(input_text) + sum(
        len(q.prompt) + sum(len(opt) for opt in q.options) for q in questions
    )
    return max(1, math.ceil(total_chars / _CHARS_PER_TOKEN))


class AdvisoryUtilityResource:
    """Isolated utility resource orchestrating one advisory evaluation call."""

    def __init__(
        self,
        *,
        config: AdvisoryConfig,
        credentials: Mapping[str, SecretStr],
        client: DecisionModelClient,
        fallback_enabled: bool = False,
        shared_dimensions: Sequence[QuotaDimension] = (),
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        """Build the isolated utility resource.

        Args:
            config: Validated :class:`AdvisoryConfig`.
            credentials: Dedicated alias -> ``SecretStr`` mapping.
            client: Provider-agnostic :class:`DecisionModelClient`.
            fallback_enabled: Defaults to ``False`` (fail-closed per T136 until
                per-model vs. shared quota scope is confirmed).
            shared_dimensions: Dimensions verified as shared across both chain
                models at the project level; accounted on combined consumption.
            clock: Monotonic clock for deterministic testing.
            wall_clock: Wall clock for quota persistence conversion.
        """
        self._config = config
        self._client = client
        self._clock = clock
        self._fallback_enabled = fallback_enabled and (config.fallback_model is not None)
        self._primary_key = advisory_bucket_key(config.provider, config.model)
        self._fallback_key = (
            advisory_bucket_key(config.provider, config.fallback_model)
            if config.fallback_model is not None
            else None
        )
        self._shared_key = (
            advisory_shared_bucket_key(config.provider) if shared_dimensions else None
        )

        dimensions_by_model: dict[tuple[str, str], Sequence[QuotaDimension]] = {
            self._primary_key: tuple(config.quota),
        }
        if self._fallback_key is not None and config.fallback_quota is not None:
            dimensions_by_model[self._fallback_key] = tuple(config.fallback_quota)
        if self._shared_key is not None:
            dimensions_by_model[self._shared_key] = tuple(shared_dimensions)

        self._key_pool = AdvisoryKeyPool(credentials)
        self._quota = QuotaTracker(
            dimensions_by_model,
            safety_margin=1.1,
            output_token_assumption=0,
            clock=clock,
            wall_clock=wall_clock,
        )
        self._cooldown = CooldownManager(
            default_duration=60.0,
            clock=clock,
            wall_clock=wall_clock,
            store=None,
        )
        self._breaker = AdvisoryCircuitBreaker(
            failure_threshold=config.breaker_failure_threshold,
            cooldown_seconds=config.breaker_cooldown_seconds,
            clock=clock,
        )
        self._tier_latched = False

    @property
    def tier_latched(self) -> bool:
        """True once a non-free-tier indication permanently disabled the stage."""
        return self._tier_latched

    @property
    def key_pool(self) -> AdvisoryKeyPool:
        """Dedicated credential pool (no chat ``KeyManager`` dependency)."""
        return self._key_pool

    @property
    def quota(self) -> QuotaTracker:
        """Isolated quota tracker under the reserved ``"advisory"`` namespace."""
        return self._quota

    @property
    def breaker(self) -> AdvisoryCircuitBreaker:
        """Process-local circuit breaker."""
        return self._breaker

    def export_windows(self) -> list[dict[str, Any]]:
        """Export advisory quota windows for persistence in ``quota_windows``."""
        return self._quota.export_windows()

    def import_windows(self, rows: Sequence[Mapping[str, Any]]) -> int:
        """Restore advisory quota windows from persisted ``quota_windows`` rows."""
        return self._quota.import_windows(rows)

    async def evaluate(
        self,
        *,
        input_text: str,
        questions: Sequence[DecisionQuestion],
    ) -> UtilityCallResult:
        """Execute at most one primary call and (on quota exhaustion only) one fallback."""
        started = self._clock()
        if self._tier_latched:
            return self._skip(
                AdvisorySkipReason.NON_FREE_TIER,
                started=started,
                tier_latched=True,
            )

        if not self._breaker.allow():
            return self._skip(AdvisorySkipReason.BREAKER_OPEN, started=started)

        breaker_settled = False
        try:
            selected = self._key_pool.select()
            if selected is None:
                return self._skip(AdvisorySkipReason.NO_CREDENTIALS, started=started)
            alias, api_key = selected

            q_tuple = tuple(questions)
            est_tokens = _estimate_input_tokens(input_text, q_tuple)

            # --- Primary attempt ---
            fallback_trigger: FallbackTrigger | None = None
            if self._cooldown.is_cooling(*self._primary_key):
                if not self._fallback_enabled or self._fallback_key is None:
                    return self._skip(
                        AdvisorySkipReason.COOLDOWN,
                        started=started,
                        model_used=self._config.model,
                    )
                fallback_trigger = FallbackTrigger.PRIMARY_QUOTA_GATE
            else:
                primary_res = await self._reserve_with_shared(self._primary_key, est_tokens)
                if primary_res is None:
                    if not self._fallback_enabled or self._fallback_key is None:
                        return self._skip(
                            AdvisorySkipReason.QUOTA_EXHAUSTED,
                            started=started,
                            model_used=self._config.model,
                        )
                    fallback_trigger = FallbackTrigger.PRIMARY_QUOTA_GATE
                else:
                    result, quota_error, settled = await self._dispatch_once(
                        model=self._config.model,
                        bucket_key=self._primary_key,
                        reservations=primary_res,
                        alias=alias,
                        api_key=api_key,
                        input_text=input_text,
                        questions=q_tuple,
                        started=started,
                        is_fallback_attempt=False,
                        fallback_trigger=None,
                    )
                    breaker_settled = settled
                    if not quota_error:
                        return result
                    if not self._fallback_enabled or self._fallback_key is None:
                        return result
                    fallback_trigger = FallbackTrigger.PRIMARY_QUOTA_ERROR

            # --- Single quota-exhaustion-only fallback attempt ---
            assert self._config.fallback_model is not None
            assert self._fallback_key is not None
            if self._cooldown.is_cooling(*self._fallback_key):
                return self._skip(
                    AdvisorySkipReason.COOLDOWN,
                    started=started,
                    model_used=self._config.fallback_model,
                    fallback_trigger=fallback_trigger,
                )

            fallback_res = await self._reserve_with_shared(self._fallback_key, est_tokens)
            if fallback_res is None:
                return self._skip(
                    AdvisorySkipReason.QUOTA_EXHAUSTED,
                    started=started,
                    model_used=self._config.fallback_model,
                    fallback_trigger=fallback_trigger,
                )

            result, _, settled = await self._dispatch_once(
                model=self._config.fallback_model,
                bucket_key=self._fallback_key,
                reservations=fallback_res,
                alias=alias,
                api_key=api_key,
                input_text=input_text,
                questions=q_tuple,
                started=started,
                is_fallback_attempt=True,
                fallback_trigger=fallback_trigger,
            )
            breaker_settled = settled
            return result
        finally:
            if not breaker_settled:
                self._breaker.release_probe()

    async def _reserve_with_shared(
        self, bucket_key: tuple[str, str], est_tokens: int
    ) -> list[Reservation] | None:
        if self._shared_key is not None and not self._quota.available(*self._shared_key):
            return None
        if not self._quota.available(*bucket_key):
            return None
        shared_res: Reservation | None = None
        if self._shared_key is not None:
            shared_res = await self._quota.reserve(*self._shared_key, est_tokens)
            if shared_res is None:
                return None
        model_res = await self._quota.reserve(*bucket_key, est_tokens)
        if model_res is None:
            if shared_res is not None:
                await self._quota.cancel(shared_res)
            return None
        return [r for r in (shared_res, model_res) if r is not None]

    async def _reconcile_all(
        self, reservations: Sequence[Reservation], actual_tokens: int | None
    ) -> None:
        for res in reservations:
            await self._quota.reconcile(res, actual_tokens)

    async def _dispatch_once(
        self,
        *,
        model: str,
        bucket_key: tuple[str, str],
        reservations: Sequence[Reservation],
        alias: str,
        api_key: SecretStr,
        input_text: str,
        questions: tuple[DecisionQuestion, ...],
        started: float,
        is_fallback_attempt: bool,
        fallback_trigger: FallbackTrigger | None,
    ) -> tuple[UtilityCallResult, bool, bool]:
        """Dispatch once; returns ``(result, is_quota_error, breaker_settled)``."""
        dispatched = False
        try:
            request = DecisionRequest(
                model=model,
                input_text=input_text,
                questions=questions,
                timeout_seconds=self._config.timeout_seconds,
            )
            dispatched = True
            response = await self._client.evaluate(request, api_key)
        except DecisionNonFreeTierError:
            await self._reconcile_all(reservations, None)
            self._tier_latched = True
            return (
                self._skip(
                    AdvisorySkipReason.NON_FREE_TIER,
                    started=started,
                    model_used=model,
                    quota_fallback_used=False,
                    fallback_trigger=fallback_trigger,
                    tier_latched=True,
                ),
                False,
                False,
            )
        except DecisionAuthError:
            await self._reconcile_all(reservations, None)
            self._key_pool.suspend(alias)
            return (
                self._skip(
                    AdvisorySkipReason.AUTH_ERROR,
                    started=started,
                    model_used=model,
                    quota_fallback_used=False,
                    fallback_trigger=fallback_trigger,
                ),
                False,
                False,
            )
        except DecisionQuotaExhaustedError as exc:
            await self._reconcile_all(reservations, None)
            await self._cooldown.enter(
                bucket_key[0],
                bucket_key[1],
                provider_hint=exc.retry_after,
                reason="quota_exhausted",
            )
            return (
                self._skip(
                    AdvisorySkipReason.QUOTA_EXHAUSTED,
                    started=started,
                    model_used=model,
                    quota_fallback_used=False,
                    fallback_trigger=fallback_trigger,
                ),
                True,
                False,
            )
        except (DecisionTimeoutError, DecisionInvalidResponseError, DecisionProviderError) as exc:
            await self._reconcile_all(reservations, None)
            opened = self._breaker.record_failure()
            return (
                self._skip(
                    exc.skip_reason,
                    started=started,
                    model_used=model,
                    quota_fallback_used=False,
                    fallback_trigger=fallback_trigger,
                    breaker_opened=opened,
                ),
                False,
                True,
            )
        except Exception:
            if dispatched:
                await self._reconcile_all(reservations, None)
            else:
                for res in reservations:
                    await self._quota.cancel(res)
            opened = self._breaker.record_failure()
            return (
                self._skip(
                    AdvisorySkipReason.PROVIDER_ERROR,
                    started=started,
                    model_used=model,
                    quota_fallback_used=False,
                    fallback_trigger=fallback_trigger,
                    breaker_opened=opened,
                ),
                False,
                True,
            )

        await self._reconcile_all(reservations, response.usage.input_tokens)
        if response.tier_hint == "non_free":
            self._tier_latched = True
            return (
                self._skip(
                    AdvisorySkipReason.NON_FREE_TIER,
                    started=started,
                    model_used=model,
                    quota_fallback_used=False,
                    fallback_trigger=fallback_trigger,
                    tier_latched=True,
                ),
                False,
                False,
            )

        self._key_pool.mark_used(alias)
        self._breaker.record_success()
        latency_ms = round((self._clock() - started) * 1000.0, 3)
        return (
            UtilityCallResult(
                ok=True,
                response=response,
                model_used=model,
                quota_fallback_used=is_fallback_attempt,
                fallback_trigger=fallback_trigger,
                latency_ms=latency_ms,
            ),
            False,
            True,
        )

    def _skip(
        self,
        reason: AdvisorySkipReason,
        *,
        started: float,
        model_used: str | None = None,
        quota_fallback_used: bool = False,
        fallback_trigger: FallbackTrigger | None = None,
        tier_latched: bool = False,
        breaker_opened: bool = False,
    ) -> UtilityCallResult:
        latency_ms = round((self._clock() - started) * 1000.0, 3)
        return UtilityCallResult(
            ok=False,
            skip_reason=reason,
            model_used=model_used,
            quota_fallback_used=quota_fallback_used,
            fallback_trigger=fallback_trigger,
            latency_ms=latency_ms,
            tier_latched=tier_latched,
            breaker_opened=breaker_opened,
        )
