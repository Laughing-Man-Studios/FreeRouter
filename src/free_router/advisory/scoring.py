"""Bounded cost-aware advisory scoring and content-free explainability DTOs.

Implements the versioned ``v1`` signal-to-weight mapping (spec §7), the
``cheapest_adequate`` (default) and ``quality_first`` (opt-in) selection
policies (spec §8), and the closed-schema ``AdvisoryDecisionRecord`` emitted in
``RoutingDecision`` and structured logs (spec §10).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from free_router.advisory.types import (
    AdvisorySkipReason,
    FallbackTrigger,
    QuestionAnswer,
)
from free_router.core.config import AdvisoryConfig, ConfigError, ModelConfig, RoutingWeights

if TYPE_CHECKING:
    from free_router.core.routing import ModelScore

__all__ = [
    "AdvisoryDecisionRecord",
    "AdvisoryQuestionRecord",
    "AdvisoryScoreAdjustment",
    "AdvisoryScoringResult",
    "AdvisoryWeightAdjustments",
    "apply_advisory_scoring",
    "compute_v1_weight_adjustments",
    "cost_component",
]

_DIFFICULTY_LABELS: frozenset[str] = frozenset({"1", "2", "3", "4", "5"})
_SCORE_PRECISION = 6


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class AdvisoryQuestionRecord(BaseModel):
    """Content-free probability distribution and confidence for one question."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    question_id: str
    option_probabilities: dict[str, float]
    confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)


class AdvisoryWeightAdjustments(BaseModel):
    """Per-dimension weight delta factors or effective adjusted weights."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    quality: float
    cost: float
    tool_support: float
    latency: float


class AdvisoryScoreAdjustment(BaseModel):
    """Per-eligible-candidate score delta produced by advisory reweighting."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str
    cost_prior: float | None = None
    baseline_score: float
    adjusted_score: float
    delta: float


class AdvisoryDecisionRecord(BaseModel):
    """Closed-schema, content-free explainability record for one ``free`` decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["shadow", "active"]
    status: Literal["evaluated", "shadowed", "skipped"]
    skip_reason: AdvisorySkipReason | None = None
    client_id: str | None = None
    question_set_version: str
    questions: tuple[AdvisoryQuestionRecord, ...] = ()
    signals_applied: bool = False
    weight_adjustments: AdvisoryWeightAdjustments | None = None
    adjusted_weights: AdvisoryWeightAdjustments | None = None
    score_adjustments: tuple[AdvisoryScoreAdjustment, ...] = ()
    baseline_selected: str
    hypothetical_selected: str | None = None
    selected: str
    latency_ms: float = 0.0
    cache_hit: bool = False
    selection_policy: Literal["cheapest_adequate", "quality_first"]
    model_used: str | None = None
    quota_fallback_used: bool = False
    fallback_trigger: FallbackTrigger | None = None


@dataclass(frozen=True, slots=True)
class AdvisoryScoringResult:
    """Result of applying bounded advisory scoring to eligible candidates."""

    ranked: list[tuple[int, ModelConfig, ModelScore]]
    weight_adjustments: AdvisoryWeightAdjustments
    adjusted_weights: AdvisoryWeightAdjustments
    score_adjustments: tuple[AdvisoryScoreAdjustment, ...]
    hypothetical_selected: str
    signals_applied: bool = True


def cost_component(cost_prior: float | None) -> float:
    """Normalize a relative free-tier quota/token cost prior into ``(0, 1)``.

    Lower ``routing.cost`` yields a higher component. Missing, non-finite, or
    non-positive priors fail closed with :class:`ConfigError`.
    """
    if cost_prior is None or not math.isfinite(cost_prior) or cost_prior <= 0:
        raise ConfigError(
            "Invalid or missing routing.cost prior under 'cheapest_adequate' policy "
            "(must be a finite positive number)."
        )
    return 1.0 / (1.0 + cost_prior)


def _normalize_answer(answer: QuestionAnswer) -> tuple[dict[str, float], float] | None:
    """Normalize finite non-negative option probabilities to sum to 1."""
    clean: dict[str, float] = {}
    for label, prob in answer.option_probabilities.items():
        if math.isfinite(prob) and prob >= 0.0:
            clean[label] = prob
    total = sum(clean.values())
    if not math.isfinite(total) or total <= 0.0:
        return None
    confidence = _clamp(answer.confidence, 0.0, 1.0) if math.isfinite(answer.confidence) else 0.0
    return ({k: v / total for k, v in clean.items()}, confidence)


def compute_v1_weight_adjustments(
    answers: Sequence[QuestionAnswer],
    *,
    max_weight_adjustment: float,
    base_weights: RoutingWeights,
    selection_policy: Literal["cheapest_adequate", "quality_first"],
) -> tuple[AdvisoryWeightAdjustments, AdvisoryWeightAdjustments]:
    """Compute bounded ``v1`` weight deltas and effective adjusted weights (spec §7)."""
    by_id: dict[str, tuple[dict[str, float], float]] = {}
    for answer in answers:
        normalized = _normalize_answer(answer)
        if normalized is not None:
            by_id[answer.question_id] = normalized

    # Canonical question: difficulty
    d = 0.0
    c_diff = 0.0
    diff_entry = by_id.get("difficulty")
    if diff_entry is not None:
        diff_probs, c_diff = diff_entry
        diff_total = sum(p for label, p in diff_probs.items() if label in _DIFFICULTY_LABELS)
        if diff_total > 0.0:
            expected_difficulty = sum(
                float(int(label)) * (p / diff_total)
                for label, p in diff_probs.items()
                if label in _DIFFICULTY_LABELS
            )
            d = _clamp((expected_difficulty - 3.0) / 2.0, -1.0, 1.0)
        else:
            c_diff = 0.0

    # Canonical question: deep_reasoning_needed
    r = 0.0
    c_deep = 0.0
    deep_entry = by_id.get("deep_reasoning_needed")
    if deep_entry is not None:
        deep_probs, c_deep = deep_entry
        r = _clamp(2.0 * deep_probs.get("yes", 0.0) - 1.0, -1.0, 1.0)

    # Canonical question: task_type
    t_tool = 0.0
    t_latency = 0.0
    c_task = 0.0
    task_entry = by_id.get("task_type")
    if task_entry is not None:
        task_probs, c_task = task_entry
        t_tool = task_probs.get("coding", 0.0) + task_probs.get("agentic_tool_use", 0.0)
        t_latency = task_probs.get("chat_summarization", 0.0) + task_probs.get("extraction", 0.0)

    effort_bias = _clamp(d * c_diff + 0.5 * r * c_deep, -1.0, 1.0)
    quality_bias = effort_bias
    cost_bias = -effort_bias
    tool_bias = _clamp(0.5 * t_tool * c_task, -1.0, 1.0)
    latency_bias = _clamp(
        -0.5 * d * c_diff - 0.25 * r * c_deep + 0.25 * t_latency * c_task,
        -1.0,
        1.0,
    )

    magnitude = _clamp(max_weight_adjustment, 0.0, 0.5)
    deltas = AdvisoryWeightAdjustments(
        quality=magnitude * quality_bias,
        cost=magnitude * cost_bias if selection_policy == "cheapest_adequate" else 0.0,
        tool_support=magnitude * tool_bias,
        latency=magnitude * latency_bias,
    )

    cost_base = (base_weights.cost or 0.0) if selection_policy == "cheapest_adequate" else 0.0
    adjusted = AdvisoryWeightAdjustments(
        quality=base_weights.quality * (1.0 + deltas.quality),
        cost=cost_base * (1.0 + deltas.cost),
        tool_support=base_weights.tool_support * (1.0 + deltas.tool_support),
        latency=base_weights.latency * (1.0 + deltas.latency),
    )
    return deltas, adjusted


def apply_advisory_scoring(
    candidates_with_scores: Sequence[tuple[int, ModelConfig, ModelScore]],
    *,
    answers: Sequence[QuestionAnswer],
    advisory_config: AdvisoryConfig,
    base_weights: RoutingWeights,
) -> AdvisoryScoringResult:
    """Re-score and rank already-eligible candidates using advisory signals (spec §§7–8)."""
    from free_router.core.routing import ModelScore

    policy = advisory_config.selection_policy
    deltas, adjusted_weights = compute_v1_weight_adjustments(
        answers,
        max_weight_adjustment=advisory_config.max_weight_adjustment,
        base_weights=base_weights,
        selection_policy=policy,
    )

    # The v1 mapping is versioned with the question set (spec §7): a non-v1
    # set has no defined mapping and must be neutral. Likewise, a zero
    # magnitude yields no score change at all (spec §7, plan §4): the
    # cost-aware rescoring under ``cheapest_adequate`` is part of the
    # adjustment, so bypass it and reproduce the baseline scores exactly.
    magnitude = _clamp(advisory_config.max_weight_adjustment, 0.0, 0.5)
    if advisory_config.question_set.version != "v1" or magnitude == 0.0:
        zero_deltas = AdvisoryWeightAdjustments(
            quality=0.0, cost=0.0, tool_support=0.0, latency=0.0
        )
        neutral_adjusted = AdvisoryWeightAdjustments(
            quality=base_weights.quality,
            cost=(base_weights.cost or 0.0) if policy == "cheapest_adequate" else 0.0,
            tool_support=base_weights.tool_support,
            latency=base_weights.latency,
        )
        baseline_ranked = sorted(candidates_with_scores, key=lambda item: (-item[2].total, item[0]))
        return AdvisoryScoringResult(
            ranked=list(baseline_ranked),
            weight_adjustments=zero_deltas,
            adjusted_weights=AdvisoryWeightAdjustments(
                quality=round(neutral_adjusted.quality, _SCORE_PRECISION),
                cost=round(neutral_adjusted.cost, _SCORE_PRECISION),
                tool_support=round(neutral_adjusted.tool_support, _SCORE_PRECISION),
                latency=round(neutral_adjusted.latency, _SCORE_PRECISION),
            ),
            score_adjustments=tuple(
                AdvisoryScoreAdjustment(
                    model=model.id,
                    cost_prior=model.routing.cost if model.routing is not None else None,
                    baseline_score=round(baseline_score.total, _SCORE_PRECISION),
                    adjusted_score=round(baseline_score.total, _SCORE_PRECISION),
                    delta=0.0,
                )
                for _, model, baseline_score in candidates_with_scores
            ),
            hypothetical_selected=baseline_ranked[0][1].id,
            signals_applied=False,
        )

    w_total = (
        adjusted_weights.quality
        + adjusted_weights.cost
        + adjusted_weights.tool_support
        + adjusted_weights.latency
    )
    if not math.isfinite(w_total) or w_total <= 0.0:
        raise ConfigError("Effective advisory weights must have a positive finite total.")

    rescored: list[tuple[int, ModelConfig, ModelScore, ModelScore]] = []
    score_adjustments: list[AdvisoryScoreAdjustment] = []

    for idx, model, baseline_score in candidates_with_scores:
        q_comp = baseline_score.components["quality"]
        t_comp = baseline_score.components["tool_support"]
        l_comp = baseline_score.components["latency"]

        c_quality = (adjusted_weights.quality * q_comp) / w_total
        c_tool = (adjusted_weights.tool_support * t_comp) / w_total
        c_latency = (adjusted_weights.latency * l_comp) / w_total

        contributions: dict[str, float] = {
            "quality": c_quality,
            "tool_support": c_tool,
            "latency": c_latency,
        }
        components: dict[str, float] = {
            "quality": q_comp,
            "tool_support": t_comp,
            "latency": l_comp,
        }

        # The declared cost prior is always recorded (spec §10), even under
        # ``quality_first`` where it does not participate in scoring.
        cost_prior: float | None = model.routing.cost if model.routing is not None else None
        c_cost = 0.0
        if policy == "cheapest_adequate":
            c_comp = cost_component(cost_prior)
            c_cost = (adjusted_weights.cost * c_comp) / w_total
            contributions["cost"] = c_cost
            components["cost"] = c_comp

        new_base = c_quality + c_tool + c_latency + c_cost
        multiplier = baseline_score.multiplier
        new_total = (
            new_base
            if multiplier == 1.0 and 0.0 <= new_base <= 1.0
            else _clamp(new_base * multiplier, 0.0, 1.0)
        )

        new_score = ModelScore(
            total=new_total,
            base=new_base,
            multiplier=multiplier,
            contributions=contributions,
            components=components,
            observed=baseline_score.observed,
        )
        rescored.append((idx, model, baseline_score, new_score))
        score_adjustments.append(
            AdvisoryScoreAdjustment(
                model=model.id,
                cost_prior=cost_prior,
                baseline_score=round(baseline_score.total, _SCORE_PRECISION),
                adjusted_score=round(new_total, _SCORE_PRECISION),
                delta=round(new_total - baseline_score.total, _SCORE_PRECISION),
            )
        )

    if policy == "cheapest_adequate":
        ranked_tuples = sorted(rescored, key=lambda item: (-item[3].total, item[0]))
    else:
        top_baseline = max(item[2].total for item in rescored)
        margin = advisory_config.near_tie_margin
        if margin == 0.0:
            in_band = [item for item in rescored if item[2].total == top_baseline]
            out_of_band = [item for item in rescored if item[2].total != top_baseline]
        else:
            in_band = [item for item in rescored if top_baseline - item[2].total <= margin]
            out_of_band = [item for item in rescored if top_baseline - item[2].total > margin]
        in_band.sort(key=lambda item: (-item[3].total, item[0]))
        out_of_band.sort(key=lambda item: (-item[2].total, item[0]))
        ranked_tuples = in_band + out_of_band

    ranked = [(idx, model, new_score) for idx, model, _, new_score in ranked_tuples]
    return AdvisoryScoringResult(
        ranked=ranked,
        weight_adjustments=AdvisoryWeightAdjustments(
            quality=round(deltas.quality, _SCORE_PRECISION),
            cost=round(deltas.cost, _SCORE_PRECISION),
            tool_support=round(deltas.tool_support, _SCORE_PRECISION),
            latency=round(deltas.latency, _SCORE_PRECISION),
        ),
        adjusted_weights=AdvisoryWeightAdjustments(
            quality=round(adjusted_weights.quality, _SCORE_PRECISION),
            cost=round(adjusted_weights.cost, _SCORE_PRECISION),
            tool_support=round(adjusted_weights.tool_support, _SCORE_PRECISION),
            latency=round(adjusted_weights.latency, _SCORE_PRECISION),
        ),
        score_adjustments=tuple(score_adjustments),
        hypothetical_selected=ranked[0][1].id,
        signals_applied=True,
    )
