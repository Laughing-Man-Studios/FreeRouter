"""Scoring, ranking and selection for the router-controlled model (spec M4, ADR-0010).

Pure functions for scoring model candidates using static operator-declared priors,
enforcing hard eligibility constraints (capabilities, quota, and cooldown),
ranking surviving candidates deterministically with configuration order as a tie-breaker,
and producing an explainable RoutingDecision record before dispatch.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict

from free_router.core.capabilities import (
    CapacityProbe,
    Mismatch,
    RequestRequirements,
    Target,
    mismatch,
    resolve_target,
)
from free_router.core.config import Config, ModelConfig, RoutingConfig, RoutingWeights
from free_router.core.exceptions import (
    CapabilityUnsatisfiableError,
    ContextWindowExceededError,
    PersistenceUnavailableError,
    ProviderRateLimitError,
    RouterBaseError,
    StreamingUnsupportedError,
    UnsupportedModelError,
)
from free_router.core.telemetry import ObservedEstimate

__all__ = [
    "CandidateObserved",
    "EstimateLookup",
    "EstimatePolicyRecord",
    "Exclusion",
    "FREE_MODEL_ID",
    "ModelScore",
    "RankedCandidate",
    "RoutingDecision",
    "RoutingPreview",
    "preview_selection",
    "rank_candidates",
    "resolve_request",
    "score_model",
    "select_model",
]

FREE_MODEL_ID: Literal["free"] = "free"
"""The router-controlled virtual model identifier. Case-sensitive."""

DEFAULT_RELIABILITY_FLOOR = 0.5
"""Fallback reliability floor when telemetry policy is not configured (spec §4)."""

EstimateLookup = Callable[[str, str], ObservedEstimate | None]
"""Returns current observed estimates for ``(provider, provider_id)``, or None."""


class ModelScore(BaseModel):
    """The computed score for an eligible model under a routing policy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    total: float
    base: float
    multiplier: float
    contributions: dict[str, float]
    """Weighted contribution of each dimension, divided by total weights."""
    components: dict[str, float]
    """Raw unweighted normalized components in [0.0, 1.0]."""
    observed: ObservedEstimate | None = None


class CandidateObserved(BaseModel):
    """Observed telemetry inputs that produced a candidate's score (M5, spec §9)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reliability: float
    multiplier: float
    latency_ms: float
    latency_source: Literal["observed", "prior"]
    samples: int
    latency_samples: int


class EstimatePolicyRecord(BaseModel):
    """Telemetry estimator policy active for a routing decision (M5, spec §9)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool
    half_life_seconds: float | None = None
    min_samples: int | None = None
    reliability_floor: float | None = None


class RankedCandidate(BaseModel):
    """A scored model candidate in rank order."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str
    score: float
    contributions: dict[str, float]
    components: dict[str, float]
    observed: CandidateObserved


class Exclusion(BaseModel):
    """A model removed from selection with its reason code."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str
    reason: str
    detail: str | None = None


class RoutingDecision(BaseModel):
    """Explainability record emitted for every auto-selection (spec §6, M5 spec §9)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    requested: str = FREE_MODEL_ID
    selected: str
    score: float
    contributions: dict[str, float]
    weights: RoutingWeights
    estimates: EstimatePolicyRecord
    candidates: tuple[RankedCandidate, ...]
    excluded: tuple[Exclusion, ...]


class RoutingPreview(BaseModel):
    """Side-effect-free simulated ranking preview result (M7 spec §4)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    weights: RoutingWeights
    normalized_weights: dict[str, float]
    latency_ceiling_ms: int
    requirements: RequestRequirements
    selected: str | None
    score: float | None
    contributions: dict[str, float] | None
    estimates: EstimatePolicyRecord
    candidates: tuple[RankedCandidate, ...]
    excluded: tuple[Exclusion, ...]


def score_model(
    model: ModelConfig,
    policy: RoutingConfig,
    estimates: ObservedEstimate | None = None,
    *,
    reliability_floor: float = DEFAULT_RELIABILITY_FLOOR,
) -> ModelScore | None:
    """Score a candidate model under a routing policy.

    Returns ``None`` when the model does not declare routing priors (spec R10).

    Dimensions (spec §4):
    - quality_component = quality / 100
    - tool_component = 1 if supports_tools is usable and true, else 0 (assumed counts as 0)
    - latency_component = max(0, 1 - latency_ms / latency_ceiling_ms)

    When ``estimates`` is provided and meets the per-metric sample floors:
    - observed total latency replaces the operator latency prior;
    - a bounded reliability multiplier ``floor + (1 - floor) * success_rate``
      is applied to the weighted base score, clamped to ``[0, 1]``.
    """
    if model.routing is None:
        return None

    quality_comp = model.routing.quality / 100.0

    tool_comp = (
        1.0
        if (
            model.capabilities.supports_tools.is_usable
            and model.capabilities.supports_tools.value is True
        )
        else 0.0
    )

    if estimates is not None and estimates.has_latency:
        assert estimates.latency_ms is not None
        latency_ms = estimates.latency_ms
    else:
        latency_ms = float(model.routing.latency_ms)
    latency_comp = max(0.0, 1.0 - (latency_ms / policy.latency_ceiling_ms))

    weights = policy.weights
    w_total = weights.quality + weights.tool_support + weights.latency

    c_quality = (weights.quality * quality_comp) / w_total
    c_tool = (weights.tool_support * tool_comp) / w_total
    c_latency = (weights.latency * latency_comp) / w_total
    base = c_quality + c_tool + c_latency

    if estimates is not None and estimates.has_reliability:
        assert estimates.success_rate is not None
        reliability = max(0.0, min(1.0, estimates.success_rate))
        multiplier = max(0.0, min(1.0, reliability_floor + (1.0 - reliability_floor) * reliability))
    else:
        multiplier = 1.0

    total = (
        base if multiplier == 1.0 and 0.0 <= base <= 1.0 else max(0.0, min(1.0, base * multiplier))
    )

    return ModelScore(
        total=total,
        base=base,
        multiplier=multiplier,
        contributions={
            "quality": c_quality,
            "tool_support": c_tool,
            "latency": c_latency,
        },
        components={
            "quality": quality_comp,
            "tool_support": tool_comp,
            "latency": latency_comp,
        },
        observed=estimates,
    )


def rank_candidates(
    candidates_with_scores: list[tuple[int, ModelConfig, ModelScore]],
) -> list[tuple[ModelConfig, ModelScore]]:
    """Sort surviving scored candidates deterministically.

    Sorts by ``(-total_score, config_index)`` so ties resolve to declaration order
    and the same configuration always produces the same ranking (spec §4, ADR-0010).
    """
    sorted_items = sorted(
        candidates_with_scores,
        key=lambda item: (-item[2].total, item[0]),
    )
    return [(model, score) for _, model, score in sorted_items]


def _capability_reason(
    m: Mismatch,
    model: ModelConfig,
    requirements: RequestRequirements,
) -> str:
    """Name the reason code for a capability exclusion (spec §6)."""
    if m.code == "streaming_unsupported":
        return "streaming"
    if m.code == "context_window_exceeded":
        return "context_window"
    if m.param == "tools":
        return "tools"
    if m.param == "response_format":
        return "response_format"
    if m.param == "messages":
        caps = model.capabilities
        vision_usable = caps.supports_vision.is_usable and caps.supports_vision.value is True
        if requirements.requires_vision and not vision_usable:
            return "vision"
        # An unverified window reports as "context_window" too: the request
        # cannot be shown to fit, and that is the constraint that failed.
        return "context_window"
    return "capability_unsatisfiable"


def _capability_error(m: Mismatch) -> RouterBaseError:
    """The M3 error a capability mismatch would raise on its own."""
    if m.code == "streaming_unsupported":
        return StreamingUnsupportedError(m.detail, param="stream")
    if m.code == "context_window_exceeded":
        return ContextWindowExceededError(m.detail, param="messages")
    return CapabilityUnsatisfiableError(m.detail, param=m.param)


def _capacity_reason(error: RouterBaseError) -> str:
    """Name the reason code for a capacity exclusion (spec §3 step 2).

    Derived from the exception type, not from message text: dispatch already
    distinguishes cooling (429), an unrecordable limit, and exhausted/breached
    capacity, and those are the distinctions an operator needs in the log.
    """
    if isinstance(error, ProviderRateLimitError):
        return "cooling"
    if isinstance(error, PersistenceUnavailableError):
        return "persistence_degraded"
    return "no_quota"


def _candidate_observed(model: ModelConfig, score: ModelScore) -> CandidateObserved:
    """Build the explainability record for one candidate's observed inputs."""
    assert model.routing is not None
    est = score.observed
    has_rel = est is not None and est.has_reliability
    has_lat = est is not None and est.has_latency
    reliability = (
        round(max(0.0, min(1.0, est.success_rate)), 3)
        if (has_rel and est is not None and est.success_rate is not None)
        else 1.0
    )
    latency_ms = (
        round(est.latency_ms, 3)
        if (has_lat and est is not None and est.latency_ms is not None)
        else float(model.routing.latency_ms)
    )
    return CandidateObserved(
        reliability=reliability,
        multiplier=round(score.multiplier, 3),
        latency_ms=latency_ms,
        latency_source="observed" if has_lat else "prior",
        # Spec §9: below the per-metric floor the record says so with zero samples,
        # because no observed value produced the score.
        samples=est.outcome_samples if (has_rel and est is not None) else 0,
        latency_samples=est.latency_samples if (has_lat and est is not None) else 0,
    )


def _estimate_policy_record(config: Config) -> EstimatePolicyRecord:
    """Build the top-level estimator policy summary for RoutingDecision."""
    if config.telemetry is not None:
        return EstimatePolicyRecord(
            enabled=True,
            half_life_seconds=config.telemetry.half_life_seconds,
            min_samples=config.telemetry.min_samples,
            reliability_floor=config.telemetry.reliability_floor,
        )
    return EstimatePolicyRecord(enabled=False)


def _evaluate_candidates(
    config: Config,
    requirements: RequestRequirements,
    *,
    capacity_probe: CapacityProbe | None = None,
    estimate_lookup: EstimateLookup | None = None,
) -> tuple[
    list[tuple[int, ModelConfig, ModelScore]],
    list[Exclusion],
    RouterBaseError | None,
    RouterBaseError | None,
]:
    """Run filtering, capacity probe, priors check, and scoring for all models."""
    assert config.routing is not None
    excluded: list[Exclusion] = []
    candidates_with_scores: list[tuple[int, ModelConfig, ModelScore]] = []

    first_capability_error: RouterBaseError | None = None
    first_scoreable_capacity_error: RouterBaseError | None = None

    for idx, model in enumerate(config.models):
        m = mismatch(model, requirements)
        if m is not None:
            excluded.append(
                Exclusion(
                    model=model.id,
                    reason=_capability_reason(m, model, requirements),
                    detail=m.detail,
                )
            )
            if first_capability_error is None:
                first_capability_error = _capability_error(m)
            continue

        if capacity_probe is not None:
            unavailable = capacity_probe(model, requirements.input_tokens)
            if unavailable is not None:
                excluded.append(
                    Exclusion(
                        model=model.id,
                        reason=_capacity_reason(unavailable),
                        detail=str(unavailable),
                    )
                )
                if model.routing is not None and first_scoreable_capacity_error is None:
                    first_scoreable_capacity_error = unavailable
                continue

        if model.routing is None:
            excluded.append(
                Exclusion(
                    model=model.id,
                    reason="not_configured_for_routing",
                    detail="no routing priors",
                )
            )
            continue

        reliability_floor = (
            config.telemetry.reliability_floor
            if config.telemetry is not None
            else DEFAULT_RELIABILITY_FLOOR
        )
        estimates = (
            estimate_lookup(model.provider, model.provider_id)
            if estimate_lookup is not None
            else None
        )
        score = score_model(
            model,
            config.routing,
            estimates,
            reliability_floor=reliability_floor,
        )
        assert score is not None
        candidates_with_scores.append((idx, model, score))

    return (
        candidates_with_scores,
        excluded,
        first_capability_error,
        first_scoreable_capacity_error,
    )


def _ranked_candidate_records(
    ranked: list[tuple[ModelConfig, ModelScore]],
) -> tuple[RankedCandidate, ...]:
    return tuple(
        RankedCandidate(
            model=m.id,
            score=round(s.total, 3),
            contributions={k: round(v, 3) for k, v in s.contributions.items()},
            components={k: round(v, 3) for k, v in s.components.items()},
            observed=_candidate_observed(m, s),
        )
        for m, s in ranked
    )


def preview_selection(
    config: Config,
    requirements: RequestRequirements,
    *,
    weights: RoutingWeights | None = None,
    latency_ceiling_ms: int | None = None,
    capacity_probe: CapacityProbe | None = None,
    estimate_lookup: EstimateLookup | None = None,
) -> RoutingPreview:
    """Simulate ``free`` model selection without mutating state or raising on empty survivors."""
    if config.routing is None:
        available = ", ".join(m.id for m in config.models)
        raise UnsupportedModelError(
            f"Model '{FREE_MODEL_ID}' is not available. Configured models: {available}.",
            param="model",
        )

    effective_weights = weights if weights is not None else config.routing.weights
    effective_ceiling = (
        latency_ceiling_ms if latency_ceiling_ms is not None else config.routing.latency_ceiling_ms
    )
    overlay_policy = RoutingConfig(weights=effective_weights, latency_ceiling_ms=effective_ceiling)
    overlay_config = config.model_copy(update={"routing": overlay_policy})

    w_total = effective_weights.quality + effective_weights.tool_support + effective_weights.latency
    normalized_weights = {
        "quality": effective_weights.quality / w_total,
        "tool_support": effective_weights.tool_support / w_total,
        "latency": effective_weights.latency / w_total,
    }

    candidates_with_scores, excluded, _cap_err, _cap_probe_err = _evaluate_candidates(
        overlay_config,
        requirements,
        capacity_probe=capacity_probe,
        estimate_lookup=estimate_lookup,
    )

    if not candidates_with_scores:
        return RoutingPreview(
            weights=effective_weights,
            normalized_weights=normalized_weights,
            latency_ceiling_ms=effective_ceiling,
            requirements=requirements,
            selected=None,
            score=None,
            contributions=None,
            estimates=_estimate_policy_record(overlay_config),
            candidates=(),
            excluded=tuple(excluded),
        )

    ranked = rank_candidates(candidates_with_scores)
    winner_model, winner_score = ranked[0]
    return RoutingPreview(
        weights=effective_weights,
        normalized_weights=normalized_weights,
        latency_ceiling_ms=effective_ceiling,
        requirements=requirements,
        selected=winner_model.id,
        score=round(winner_score.total, 3),
        contributions={k: round(v, 3) for k, v in winner_score.contributions.items()},
        estimates=_estimate_policy_record(overlay_config),
        candidates=_ranked_candidate_records(ranked),
        excluded=tuple(excluded),
    )


def select_model(
    config: Config,
    requirements: RequestRequirements,
    *,
    capacity_probe: CapacityProbe | None = None,
    estimate_lookup: EstimateLookup | None = None,
) -> tuple[Target, RoutingDecision]:
    """Select the highest-scoring eligible model for a 'free' request.

    Sweeps every model through:
    1. Capability filter (mismatch check).
    2. Capacity probe (Dispatcher._check_capacity).
    3. Priors check (model.routing is not None).
    4. Scoring and ranking survivors.

    Raises:
        RouterBaseError: Appropriate refusal if no candidates survive.
    """
    if config.routing is None:
        available = ", ".join(m.id for m in config.models)
        raise UnsupportedModelError(
            f"Model '{FREE_MODEL_ID}' is not available. Configured models: {available}.",
            param="model",
        )

    (
        candidates_with_scores,
        excluded,
        first_capability_error,
        first_scoreable_capacity_error,
    ) = _evaluate_candidates(
        config,
        requirements,
        capacity_probe=capacity_probe,
        estimate_lookup=estimate_lookup,
    )

    # Handle case where no model survived.
    if not candidates_with_scores:
        considered = ", ".join(f"{e.model} ({e.reason})" for e in excluded)
        base_message = (
            f"No configured model can serve '{FREE_MODEL_ID}' for this request. "
            f"Considered: {considered}."
        )

        if first_scoreable_capacity_error is not None:
            if isinstance(first_scoreable_capacity_error, ProviderRateLimitError):
                raise ProviderRateLimitError(
                    base_message,
                    retry_after=first_scoreable_capacity_error.retry_after,
                    provider_code=first_scoreable_capacity_error.provider_code,
                )
            raise type(first_scoreable_capacity_error)(base_message)

        if first_capability_error is not None:
            if isinstance(first_capability_error, StreamingUnsupportedError):
                raise StreamingUnsupportedError(base_message, param="stream")
            if isinstance(first_capability_error, ContextWindowExceededError):
                raise ContextWindowExceededError(base_message, param="messages")
            raise CapabilityUnsatisfiableError(
                base_message, param=first_capability_error.param or "messages"
            )

        raise CapabilityUnsatisfiableError(base_message, param="model")

    # 5. Rank survivors
    ranked = rank_candidates(candidates_with_scores)
    winner_model, winner_score = ranked[0]
    ranked_candidates = _ranked_candidate_records(ranked)

    decision = RoutingDecision(
        requested=FREE_MODEL_ID,
        selected=winner_model.id,
        score=round(winner_score.total, 3),
        contributions={k: round(v, 3) for k, v in winner_score.contributions.items()},
        weights=config.routing.weights,
        estimates=_estimate_policy_record(config),
        candidates=ranked_candidates,
        excluded=tuple(excluded),
    )

    target = Target(
        model=winner_model,
        selection="auto",
        substituted_from=None,
        forcing_requirement=None,
        score=winner_score,
    )
    return target, decision


def resolve_request(
    config: Config,
    requirements: RequestRequirements,
    requested_model: str,
    *,
    capacity_probe: CapacityProbe | None = None,
    estimate_lookup: EstimateLookup | None = None,
) -> tuple[Target, RoutingDecision | None]:
    """Single resolution entry point for both unary and streaming routes (spec §1, plan Part 3).

    - If requested_model == "free": evaluates routing policy and selects the best candidate.
    - If requested_model != "free": delegates to resolve_target unchanged.
    """
    if requested_model != FREE_MODEL_ID:
        target = resolve_target(
            config,
            requirements,
            requested_model,
            capacity_probe=capacity_probe,
        )
        return target, None

    if config.routing is None:
        available = ", ".join(m.id for m in config.models)
        raise UnsupportedModelError(
            f"Model '{FREE_MODEL_ID}' is not available. Configured models: {available}.",
            param="model",
        )

    return select_model(
        config,
        requirements,
        capacity_probe=capacity_probe,
        estimate_lookup=estimate_lookup,
    )
