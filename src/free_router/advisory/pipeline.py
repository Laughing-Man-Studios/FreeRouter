"""Composable privacy pipeline over Batch 1's :class:`AdvisoryUtilityResource`.

Enforces the required ordering in both ``shadow`` and ``active`` modes:
1. Per-client disable check (before extraction, cache, quota, or any call).
2. Non-free-tier latch check (before extraction or cache, so a latched stage
   can never reuse cached signals).
3. Deterministic structural input minimization and size-cap enforcement.
4. Bounded hash-only monotonic-TTL cache lookup.
5. Isolated utility-resource call on cache miss (caching valid responses only).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from free_router.advisory.cache import AdvisorySignalCache, compute_cache_key
from free_router.advisory.client_policy import check_client_policy
from free_router.advisory.minimization import extract_minimized_input
from free_router.advisory.resource import AdvisoryUtilityResource
from free_router.advisory.types import (
    AdvisorySkipReason,
    DecisionQuestion,
    FallbackTrigger,
    QuestionAnswer,
)
from free_router.core.config import AdvisoryConfig

__all__ = [
    "AdvisoryInputPipeline",
    "PreparedAdvisoryResult",
    "to_decision_questions",
]


class PreparedAdvisoryResult(BaseModel):
    """Content-free outcome produced by :class:`AdvisoryInputPipeline`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    mode: Literal["shadow", "active"]
    client_id: str
    skip_reason: AdvisorySkipReason | None = None
    cache_hit: bool = False
    answers: tuple[QuestionAnswer, ...] = ()
    model_version: str | None = None
    model_used: str | None = None
    quota_fallback_used: bool = False
    fallback_trigger: FallbackTrigger | None = None
    latency_ms: float = 0.0
    tier_latched: bool = False
    breaker_opened: bool = False


def to_decision_questions(config: AdvisoryConfig) -> tuple[DecisionQuestion, ...]:
    """Convert configured question definitions into typed decision-client questions."""
    return tuple(
        DecisionQuestion(id=q.id, prompt=q.prompt, options=tuple(q.options))
        for q in config.question_set.questions
    )


class AdvisoryInputPipeline:
    """Applies per-client disable, minimization, and caching before calling the resource."""

    def __init__(
        self,
        *,
        config: AdvisoryConfig,
        resource: AdvisoryUtilityResource,
        cache: AdvisorySignalCache | None = None,
    ) -> None:
        self._config = config
        self._resource = resource
        self._cache = (
            cache
            if cache is not None
            else AdvisorySignalCache(
                ttl_seconds=config.cache_ttl_seconds,
                max_entries=config.cache_max_entries,
            )
        )
        self._questions = to_decision_questions(config)
        self._disabled_clients = frozenset(config.disabled_clients)
        self._model_chain: tuple[str, ...] = (
            (config.model, config.fallback_model)
            if config.fallback_model is not None
            else (config.model,)
        )

    @property
    def cache(self) -> AdvisorySignalCache:
        """Process-local bounded signal cache."""
        return self._cache

    @property
    def config(self) -> AdvisoryConfig:
        """Validated advisory configuration backing this pipeline."""
        return self._config

    async def evaluate(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        raw_client_id: str | None,
    ) -> PreparedAdvisoryResult:
        """Run privacy gates, cache lookup, and (on miss) the utility resource."""
        policy = check_client_policy(raw_client_id, self._disabled_clients)
        if policy.disabled:
            return PreparedAdvisoryResult(
                ok=False,
                mode=self._config.mode,
                client_id=policy.client_id,
                skip_reason=AdvisorySkipReason.CLIENT_DISABLED,
            )

        if self._resource.tier_latched:
            return PreparedAdvisoryResult(
                ok=False,
                mode=self._config.mode,
                client_id=policy.client_id,
                skip_reason=AdvisorySkipReason.NON_FREE_TIER,
                tier_latched=True,
            )

        minimized = extract_minimized_input(
            messages,
            max_input_chars=self._config.max_input_chars,
            max_system_chars=self._config.max_system_chars,
        )
        if not minimized.ok or minimized.excerpt is None:
            return PreparedAdvisoryResult(
                ok=False,
                mode=self._config.mode,
                client_id=policy.client_id,
                skip_reason=minimized.skip_reason or AdvisorySkipReason.NO_USER_TEXT,
            )

        key = compute_cache_key(
            excerpt=minimized.excerpt,
            question_set_version=self._config.question_set.version,
            questions=self._questions,
            provider=self._config.provider,
            model_chain=self._model_chain,
        )
        cached = self._cache.get(key)
        if cached is not None:
            return PreparedAdvisoryResult(
                ok=True,
                mode=self._config.mode,
                client_id=policy.client_id,
                cache_hit=True,
                answers=cached.answers,
                model_version=cached.model_version,
                model_used=cached.model_used,
                quota_fallback_used=cached.quota_fallback_used,
                fallback_trigger=cached.fallback_trigger,
            )

        result = await self._resource.evaluate(
            input_text=minimized.excerpt.combined_text,
            questions=self._questions,
        )
        if result.ok and result.response is not None:
            model_used = result.model_used or result.response.model_version
            self._cache.put(
                key,
                response=result.response,
                model_used=model_used,
                quota_fallback_used=result.quota_fallback_used,
                fallback_trigger=result.fallback_trigger,
            )
            return PreparedAdvisoryResult(
                ok=True,
                mode=self._config.mode,
                client_id=policy.client_id,
                cache_hit=False,
                answers=result.response.answers,
                model_version=result.response.model_version,
                model_used=model_used,
                quota_fallback_used=result.quota_fallback_used,
                fallback_trigger=result.fallback_trigger,
                latency_ms=result.latency_ms,
                tier_latched=result.tier_latched,
                breaker_opened=result.breaker_opened,
            )

        skip_reason = (
            AdvisorySkipReason.INVALID_RESPONSE
            if result.ok and result.response is None
            else (result.skip_reason or AdvisorySkipReason.PROVIDER_ERROR)
        )
        return PreparedAdvisoryResult(
            ok=False,
            mode=self._config.mode,
            client_id=policy.client_id,
            skip_reason=skip_reason,
            cache_hit=False,
            model_used=result.model_used,
            quota_fallback_used=result.quota_fallback_used,
            fallback_trigger=result.fallback_trigger,
            latency_ms=result.latency_ms,
            tier_latched=result.tier_latched,
            breaker_opened=result.breaker_opened,
        )
