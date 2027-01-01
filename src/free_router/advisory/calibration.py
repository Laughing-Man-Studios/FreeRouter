"""Offline shadow-evaluation and weight-magnitude calibration replay (M8, spec §§12–12.1).

Replays recorded **shadow-mode** ``routing_decision`` JSONL log lines (or
explicit ``ShadowDecisionSample`` records) purely offline with zero provider
calls, zero database writes, zero config mutation, and no runtime auto-tuning.

Because an ``AdvisoryDecisionRecord`` alone does not carry the base routing
weights or per-candidate normalized components, the loader consumes either:

1. A full ``routing_decision`` log line produced by ``JsonFormatter`` (which
   already carries ``weights``, ``candidates``, and ``advisory`` — no log
   schema or allowlist widening is required). Only allowlisted top-level log
   keys are accepted and non-shadow (``mode != "shadow"``) lines are rejected.
2. A documented ``ShadowDecisionSample`` JSON object (``extra="forbid"``).
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from free_router.advisory.scoring import (
    AdvisoryDecisionRecord,
    compute_v1_weight_adjustments,
    cost_component,
)
from free_router.advisory.types import QuestionAnswer
from free_router.core.config import RoutingWeights
from free_router.core.logging import _ALLOWED_EXTRA_FIELDS

__all__ = [
    "CALIBRATION_LIMITATION",
    "CalibrationConfig",
    "CalibrationReport",
    "CandidateSnapshot",
    "DEFAULT_MAGNITUDE_GRID",
    "DEFAULT_NEAR_TIE_MARGIN_GRID",
    "GridPointResult",
    "MIN_AGENTIC_DECISIONS",
    "MIN_CALENDAR_DAYS",
    "MIN_COST_REDUCTION",
    "MIN_DECISIONS",
    "MIN_DISAGREEMENTS_WITH_M5",
    "MIN_LATENCY_IMPROVEMENT",
    "MIN_NON_TOOL_DECISIONS",
    "MIN_QUALITY_GAIN_PP",
    "MIN_VALID_SIGNAL_RATE",
    "ObservedModelOutcome",
    "PRE_ADMISSION_SKIP_REASONS",
    "PromotionCriteriaReport",
    "ShadowDecisionSample",
    "WorkloadClass",
    "WorkloadMetrics",
    "calibrate_shadow_samples",
    "classify_sample_workload",
    "classify_workload",
    "evaluate_promotion_criteria",
    "load_outcomes_json",
    "load_shadow_samples_jsonl",
    "main",
    "replay_candidate_setting",
]

WorkloadClass = Literal["agentic_tool", "non_tool_chat", "other"]
WorkloadSource = Literal["operator", "advisory_proxy", "mixed", "none"]
SelectionPolicy = Literal["cheapest_adequate", "quality_first"]
PrimaryOutcome = Literal["cost_reduction", "latency", "success_rate", "tool_validity"]

DEFAULT_MAGNITUDE_GRID: tuple[float, ...] = (0.0, 0.1, 0.2, 0.3, 0.4, 0.5)
"""Pre-declared ``max_weight_adjustment`` grid (spec §12.1)."""

DEFAULT_NEAR_TIE_MARGIN_GRID: tuple[float, ...] = (0.0, 0.02, 0.05)
"""Pre-declared ``near_tie_margin`` grid for ``quality_first`` (spec §12.1)."""

PRE_ADMISSION_SKIP_REASONS: frozenset[str] = frozenset(
    {
        "client_disabled",
        "no_user_text",
        "input_too_large",
        "single_candidate",
    }
)
"""Skip reasons that never reach an eligible decision-model call (spec §12)."""

_ALLOWED_ROUTING_LOG_KEYS: frozenset[str] = frozenset(
    {*_ALLOWED_EXTRA_FIELDS, "timestamp", "level", "logger", "message"}
)

# Spec §12 promotion thresholds
MIN_DECISIONS = 100
MIN_CALENDAR_DAYS = 7.0
MIN_AGENTIC_DECISIONS = 20
MIN_NON_TOOL_DECISIONS = 20
MIN_VALID_SIGNAL_RATE = 0.95
MIN_DISAGREEMENTS_WITH_M5 = 20
MIN_QUALITY_GAIN_PP = 0.02
MIN_LATENCY_IMPROVEMENT = 0.10
MIN_COST_REDUCTION = 0.10

_AGENTIC_TASKS = frozenset({"coding", "agentic_tool_use"})
_NON_TOOL_TASKS = frozenset({"chat_summarization", "extraction"})

CALIBRATION_LIMITATION = (
    "Offline calibration replays recorded shadow decision snapshots using fixed candidate sets, "
    "stored normalized components, and operator-declared relative cost priors. Logged "
    "RankedCandidate components, scores, and multipliers are rounded to 3 decimal places, which "
    "can cause slight divergence from full-precision live scoring on exact ties "
    "(near_tie_margin=0). When operator workload_label is absent, workload classification falls "
    "back to the advisory task_type answer as a proxy. Relative cost reduction reflects static "
    "routing.cost priors rather than live billing. Results from synthetic fixtures verify tooling "
    "only and are never live promotion evidence."
)


class CandidateSnapshot(BaseModel):
    """Per-candidate snapshot captured at decision time for offline replay."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str
    components: dict[str, float]
    multiplier: float = Field(default=1.0, ge=0.0, le=1.0, allow_inf_nan=False)
    baseline_score: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    cost_prior: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)


class ShadowDecisionSample(BaseModel):
    """Content-free replay input pairing baseline scoring context with advisory output."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    recorded_at: datetime
    weights: RoutingWeights
    candidates: tuple[CandidateSnapshot, ...] = Field(min_length=1)
    advisory: AdvisoryDecisionRecord
    workload_label: WorkloadClass | None = None


class ObservedModelOutcome(BaseModel):
    """Aggregated M5 observed outcome metrics for one model identifier."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str
    success_rate: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    tool_success_rate: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    mean_latency_ms: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    retry_rate: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    outcome_samples: int = Field(default=0, ge=0)
    tool_samples: int = Field(default=0, ge=0)
    latency_samples: int = Field(default=0, ge=0)
    meets_sample_floor: bool = False


class CalibrationConfig(BaseModel):
    """Pre-declared parameters for one offline calibration replay run (spec §12.1)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    selection_policy: SelectionPolicy = "cheapest_adequate"
    magnitude_grid: tuple[float, ...] = DEFAULT_MAGNITUDE_GRID
    near_tie_margin_grid: tuple[float, ...] = DEFAULT_NEAR_TIE_MARGIN_GRID
    primary_outcome: PrimaryOutcome = "cost_reduction"
    validation_split_ratio: float = Field(default=0.3, ge=0.0, lt=0.5, allow_inf_nan=False)
    min_validation_samples: int = Field(default=10, ge=1)


class WorkloadMetrics(BaseModel):
    """Outcome and guardrail metrics for one workload slice at one grid point."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workload: Literal["all", "agentic_tool", "non_tool_chat", "other"]
    sample_count: int
    disagreement_count: int
    disagreement_with_m5_count: int
    outcome_evidence_present: bool
    mean_cost_reduction: float | None = None
    mean_latency_improvement: float | None = None
    success_rate_delta: float | None = None
    tool_validity_delta: float | None = None
    retry_rate_delta: float | None = None
    guardrails_passed: bool
    objective_met: bool


class GridPointResult(BaseModel):
    """Replay metrics for one ``(selection_policy, max_weight_adjustment, near_tie_margin)``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    selection_policy: SelectionPolicy
    max_weight_adjustment: float
    near_tie_margin: float
    overall: WorkloadMetrics
    by_workload: dict[str, WorkloadMetrics]
    qualifies: bool
    validation_qualifies: bool | None = None


class PromotionCriteriaReport(BaseModel):
    """Evaluation of spec §12 promotion criteria against recorded shadow samples."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    total_decisions: int
    eligible_decision_calls: int
    non_shadow_skipped_count: int = 0
    calendar_days: float
    agentic_decisions: int
    non_tool_decisions: int
    workload_source: WorkloadSource
    valid_signal_count: int
    valid_signal_rate: float
    cache_hit_count: int
    missing_skip_reason_count: int
    skip_reason_counts: dict[str, int]
    model_used_counts: dict[str, int]
    quota_fallback_used_count: int
    non_free_tier_count: int
    user_failure_count: int
    quota_breached: bool
    disagreement_count: int
    disagreement_with_m5_count: int
    outcome_mean_cost_reduction: float | None = None
    outcome_mean_latency_improvement: float | None = None
    outcome_success_rate_delta: float | None = None
    outcome_tool_validity_delta: float | None = None
    outcome_retry_rate_delta: float | None = None
    outcome_non_regression: bool
    outcome_improved: bool
    coverage_met: bool
    health_and_zero_cost_met: bool
    outcome_met: bool
    privacy_and_docs_reviewed: bool
    criteria_1_to_3_met: bool
    unmet_criteria: tuple[str, ...]
    all_met: bool


class CalibrationReport(BaseModel):
    """Complete offline calibration report (spec §12.1)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    selection_policy: SelectionPolicy
    primary_outcome: PrimaryOutcome
    total_samples: int
    non_shadow_skipped_count: int = 0
    calibration_samples: int
    validation_samples: int
    validation_split_used: bool
    workload_source: WorkloadSource
    grid_results: tuple[GridPointResult, ...]
    selected_magnitude: float | None = None
    selected_near_tie_margin: float | None = None
    recommendation: Literal["qualifying_candidate_found", "insufficient_evidence", "stay_shadow"]
    reason: str
    limitations: tuple[str, ...] = (CALIBRATION_LIMITATION,)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def classify_workload(advisory: AdvisoryDecisionRecord) -> WorkloadClass:
    """Proxy classifier using the advisory response's winning ``task_type`` probability."""
    task_q = next((q for q in advisory.questions if q.question_id == "task_type"), None)
    if task_q is None or not task_q.option_probabilities:
        return "other"
    winning_label = max(task_q.option_probabilities.items(), key=lambda item: item[1])[0]
    if winning_label in _AGENTIC_TASKS:
        return "agentic_tool"
    if winning_label in _NON_TOOL_TASKS:
        return "non_tool_chat"
    return "other"


def classify_sample_workload(sample: ShadowDecisionSample) -> WorkloadClass:
    """Return explicit operator ``workload_label`` when present, else advisory proxy."""
    if sample.workload_label is not None:
        return sample.workload_label
    return classify_workload(sample.advisory)


def _detect_workload_source(samples: Sequence[ShadowDecisionSample]) -> WorkloadSource:
    if not samples:
        return "none"
    labeled = sum(1 for s in samples if s.workload_label is not None)
    if labeled == len(samples):
        return "operator"
    if labeled == 0:
        return "advisory_proxy"
    return "mixed"


def _answers_from_record(advisory: AdvisoryDecisionRecord) -> tuple[QuestionAnswer, ...]:
    return tuple(
        QuestionAnswer(
            question_id=q.question_id,
            option_probabilities=dict(q.option_probabilities),
            confidence=q.confidence,
        )
        for q in advisory.questions
    )


def _score_sample(
    sample: ShadowDecisionSample,
    *,
    selection_policy: SelectionPolicy,
    max_weight_adjustment: float,
    near_tie_margin: float,
) -> str:
    """Compute the winning model id for ``sample`` under a candidate setting.

    Reuses :func:`compute_v1_weight_adjustments` and :func:`cost_component`
    directly so replay math cannot diverge from live scoring.
    """
    baseline_ranked = sorted(
        enumerate(sample.candidates),
        key=lambda item: (-item[1].baseline_score, item[0]),
    )
    magnitude = _clamp(max_weight_adjustment, 0.0, 0.5)
    if (
        sample.advisory.question_set_version != "v1"
        or magnitude == 0.0
        or not sample.advisory.questions
    ):
        return baseline_ranked[0][1].model

    answers = _answers_from_record(sample.advisory)
    _, adjusted_weights = compute_v1_weight_adjustments(
        answers,
        max_weight_adjustment=magnitude,
        base_weights=sample.weights,
        selection_policy=selection_policy,
    )
    w_total = (
        adjusted_weights.quality
        + adjusted_weights.cost
        + adjusted_weights.tool_support
        + adjusted_weights.latency
    )
    if not math.isfinite(w_total) or w_total <= 0.0:
        return baseline_ranked[0][1].model

    rescored: list[tuple[int, CandidateSnapshot, float]] = []
    for idx, cand in enumerate(sample.candidates):
        q_comp = float(cand.components.get("quality", 0.0))
        t_comp = float(cand.components.get("tool_support", 0.0))
        l_comp = float(cand.components.get("latency", 0.0))
        c_quality = (adjusted_weights.quality * q_comp) / w_total
        c_tool = (adjusted_weights.tool_support * t_comp) / w_total
        c_latency = (adjusted_weights.latency * l_comp) / w_total
        c_cost = 0.0
        if selection_policy == "cheapest_adequate":
            c_cost = (adjusted_weights.cost * cost_component(cand.cost_prior)) / w_total
        new_base = c_quality + c_tool + c_latency + c_cost
        total = (
            new_base
            if cand.multiplier == 1.0 and 0.0 <= new_base <= 1.0
            else _clamp(new_base * cand.multiplier, 0.0, 1.0)
        )
        rescored.append((idx, cand, total))

    if selection_policy == "cheapest_adequate":
        return sorted(rescored, key=lambda item: (-item[2], item[0]))[0][1].model

    top_baseline = max(item[1].baseline_score for item in rescored)
    if near_tie_margin == 0.0:
        in_band = [item for item in rescored if item[1].baseline_score == top_baseline]
    else:
        in_band = [
            item for item in rescored if top_baseline - item[1].baseline_score <= near_tie_margin
        ]
    return sorted(in_band, key=lambda item: (-item[2], item[0]))[0][1].model


def _compute_outcome_deltas(
    pairs: Sequence[tuple[ShadowDecisionSample, str]],
    *,
    outcomes: Mapping[str, ObservedModelOutcome],
) -> tuple[
    int,
    int,
    float | None,
    float | None,
    float | None,
    float | None,
    float | None,
    bool,
    bool,
]:
    """Compute disagreement outcome deltas, non-regression, and improvement flags."""
    disagreements = 0
    disagreements_with_m5 = 0
    cost_reductions: list[float] = []
    latency_improvements: list[float] = []
    success_deltas: list[float] = []
    tool_deltas: list[float] = []
    retry_deltas: list[float] = []

    for sample, hyp_model in pairs:
        base_model = sample.advisory.baseline_selected
        if hyp_model == base_model:
            continue
        disagreements += 1

        by_model = {c.model: c for c in sample.candidates}
        base_cand = by_model.get(base_model)
        hyp_cand = by_model.get(hyp_model)
        base_out = outcomes.get(base_model)
        hyp_out = outcomes.get(hyp_model)
        if (
            base_out is not None
            and hyp_out is not None
            and base_out.meets_sample_floor
            and hyp_out.meets_sample_floor
        ):
            disagreements_with_m5 += 1
            if (
                base_cand is not None
                and hyp_cand is not None
                and base_cand.cost_prior is not None
                and hyp_cand.cost_prior is not None
                and base_cand.cost_prior > 0.0
            ):
                cost_reductions.append(
                    (base_cand.cost_prior - hyp_cand.cost_prior) / base_cand.cost_prior
                )
            if base_out.success_rate is not None and hyp_out.success_rate is not None:
                success_deltas.append(hyp_out.success_rate - base_out.success_rate)
            if base_out.tool_success_rate is not None and hyp_out.tool_success_rate is not None:
                tool_deltas.append(hyp_out.tool_success_rate - base_out.tool_success_rate)
            if (
                base_out.mean_latency_ms is not None
                and hyp_out.mean_latency_ms is not None
                and base_out.mean_latency_ms > 0.0
            ):
                latency_improvements.append(
                    (base_out.mean_latency_ms - hyp_out.mean_latency_ms) / base_out.mean_latency_ms
                )
            if base_out.retry_rate is not None and hyp_out.retry_rate is not None:
                retry_deltas.append(hyp_out.retry_rate - base_out.retry_rate)

    mean_cost_red = sum(cost_reductions) / len(cost_reductions) if cost_reductions else None
    mean_lat_imp = (
        sum(latency_improvements) / len(latency_improvements) if latency_improvements else None
    )
    mean_succ = sum(success_deltas) / len(success_deltas) if success_deltas else None
    mean_tool = sum(tool_deltas) / len(tool_deltas) if tool_deltas else None
    mean_retry = sum(retry_deltas) / len(retry_deltas) if retry_deltas else None

    outcome_evidence_present = disagreements_with_m5 > 0 and (
        mean_succ is not None or mean_tool is not None or mean_retry is not None
    )
    non_regression = (
        outcome_evidence_present
        and (mean_succ is None or mean_succ >= 0.0)
        and (mean_tool is None or mean_tool >= 0.0)
        and (mean_retry is None or mean_retry <= 0.0)
    )
    improved = outcome_evidence_present and (
        (mean_succ is not None and mean_succ >= MIN_QUALITY_GAIN_PP)
        or (mean_tool is not None and mean_tool >= MIN_QUALITY_GAIN_PP)
        or (mean_lat_imp is not None and mean_lat_imp >= MIN_LATENCY_IMPROVEMENT)
        or (mean_cost_red is not None and mean_cost_red >= MIN_COST_REDUCTION)
    )
    return (
        disagreements,
        disagreements_with_m5,
        mean_cost_red,
        mean_lat_imp,
        mean_succ,
        mean_tool,
        mean_retry,
        outcome_evidence_present,
        non_regression and improved,
    )


def _compute_slice_metrics(
    workload: Literal["all", "agentic_tool", "non_tool_chat", "other"],
    pairs: Sequence[tuple[ShadowDecisionSample, str]],
    *,
    outcomes: Mapping[str, ObservedModelOutcome],
    primary_outcome: PrimaryOutcome,
) -> WorkloadMetrics:
    (
        disagreements,
        disagreements_with_m5,
        mean_cost_red,
        mean_lat_imp,
        mean_succ,
        mean_tool,
        mean_retry,
        outcome_evidence_present,
        _any_improved,
    ) = _compute_outcome_deltas(pairs, outcomes=outcomes)

    guardrails_passed = (
        outcome_evidence_present
        and (mean_succ is None or mean_succ >= 0.0)
        and (mean_tool is None or mean_tool >= 0.0)
        and (mean_retry is None or mean_retry <= 0.0)
    )

    if primary_outcome == "cost_reduction":
        objective_met = mean_cost_red is not None and mean_cost_red >= MIN_COST_REDUCTION
    elif primary_outcome == "latency":
        objective_met = mean_lat_imp is not None and mean_lat_imp >= MIN_LATENCY_IMPROVEMENT
    elif primary_outcome == "success_rate":
        objective_met = mean_succ is not None and mean_succ >= MIN_QUALITY_GAIN_PP
    else:
        objective_met = mean_tool is not None and mean_tool >= MIN_QUALITY_GAIN_PP

    return WorkloadMetrics(
        workload=workload,
        sample_count=len(pairs),
        disagreement_count=disagreements,
        disagreement_with_m5_count=disagreements_with_m5,
        outcome_evidence_present=outcome_evidence_present,
        mean_cost_reduction=round(mean_cost_red, 6) if mean_cost_red is not None else None,
        mean_latency_improvement=round(mean_lat_imp, 6) if mean_lat_imp is not None else None,
        success_rate_delta=round(mean_succ, 6) if mean_succ is not None else None,
        tool_validity_delta=round(mean_tool, 6) if mean_tool is not None else None,
        retry_rate_delta=round(mean_retry, 6) if mean_retry is not None else None,
        guardrails_passed=guardrails_passed,
        objective_met=objective_met,
    )


def evaluate_promotion_criteria(
    samples: Sequence[ShadowDecisionSample],
    *,
    outcomes: Mapping[str, ObservedModelOutcome] | None = None,
    user_failure_count: int = 0,
    quota_breached: bool = False,
    privacy_and_docs_reviewed: bool = False,
) -> PromotionCriteriaReport:
    """Evaluate recorded shadow samples against spec §12 promotion criteria.

    Non-shadow records (``advisory.mode != "shadow"``) are excluded and counted
    in ``non_shadow_skipped_count`` so active decisions can never contaminate
    shadow-evaluation evidence.
    """
    outcome_map = outcomes or {}
    shadow_samples = [s for s in samples if s.advisory.mode == "shadow"]
    non_shadow_skipped = len(samples) - len(shadow_samples)
    multi_candidate = [s for s in shadow_samples if len(s.candidates) > 1]
    total = len(multi_candidate)

    if multi_candidate:
        timestamps = sorted(_ensure_utc(s.recorded_at) for s in multi_candidate)
        calendar_days = (timestamps[-1] - timestamps[0]).total_seconds() / 86400.0
    else:
        calendar_days = 0.0

    workload_counts: Counter[WorkloadClass] = Counter()
    skip_counts: Counter[str] = Counter()
    model_used_counts: Counter[str] = Counter()
    eligible_calls = 0
    valid_signals = 0
    cache_hits = 0
    missing_skip_reason = 0
    fallback_used = 0
    non_free_tier = 0
    disagreement_pairs: list[tuple[ShadowDecisionSample, str]] = []

    for sample in multi_candidate:
        adv = sample.advisory
        workload_counts[classify_sample_workload(sample)] += 1
        if adv.cache_hit:
            cache_hits += 1
        if adv.model_used is not None:
            model_used_counts[adv.model_used] += 1
        if adv.quota_fallback_used:
            fallback_used += 1

        if adv.status == "skipped" and adv.skip_reason is None:
            missing_skip_reason += 1

        is_pre_admission_skip = (
            adv.skip_reason is not None and adv.skip_reason.value in PRE_ADMISSION_SKIP_REASONS
        )
        if not is_pre_admission_skip:
            eligible_calls += 1
            if adv.status in ("evaluated", "shadowed") and adv.questions:
                valid_signals += 1

        if adv.skip_reason is not None:
            skip_counts[adv.skip_reason.value] += 1
            if adv.skip_reason.value == "non_free_tier":
                non_free_tier += 1

        if adv.hypothetical_selected is not None:
            disagreement_pairs.append((sample, adv.hypothetical_selected))

    (
        disagreements,
        disagreements_with_m5,
        mean_cost_red,
        mean_lat_imp,
        mean_succ,
        mean_tool,
        mean_retry,
        outcome_evidence_present,
        outcome_non_reg_and_improved,
    ) = _compute_outcome_deltas(disagreement_pairs, outcomes=outcome_map)

    outcome_non_regression = (
        outcome_evidence_present
        and (mean_succ is None or mean_succ >= 0.0)
        and (mean_tool is None or mean_tool >= 0.0)
        and (mean_retry is None or mean_retry <= 0.0)
    )
    outcome_improved = outcome_evidence_present and (
        (mean_succ is not None and mean_succ >= MIN_QUALITY_GAIN_PP)
        or (mean_tool is not None and mean_tool >= MIN_QUALITY_GAIN_PP)
        or (mean_lat_imp is not None and mean_lat_imp >= MIN_LATENCY_IMPROVEMENT)
        or (mean_cost_red is not None and mean_cost_red >= MIN_COST_REDUCTION)
    )

    valid_rate = (valid_signals / eligible_calls) if eligible_calls > 0 else 0.0
    agentic = workload_counts["agentic_tool"]
    non_tool = workload_counts["non_tool_chat"]

    unmet: list[str] = []
    if total < MIN_DECISIONS:
        unmet.append(f"coverage: {total} < {MIN_DECISIONS} multi-candidate free decisions")
    if calendar_days < MIN_CALENDAR_DAYS:
        unmet.append(f"coverage: {calendar_days:.2f} < {MIN_CALENDAR_DAYS:.0f} calendar days")
    if agentic < MIN_AGENTIC_DECISIONS:
        unmet.append(f"coverage: {agentic} < {MIN_AGENTIC_DECISIONS} agentic/tool decisions")
    if non_tool < MIN_NON_TOOL_DECISIONS:
        unmet.append(f"coverage: {non_tool} < {MIN_NON_TOOL_DECISIONS} non-tool chat decisions")

    if eligible_calls == 0 or valid_rate < MIN_VALID_SIGNAL_RATE:
        unmet.append(
            f"health: valid_signal_rate {valid_rate:.3f} < {MIN_VALID_SIGNAL_RATE:.2f} "
            f"over {eligible_calls} eligible calls"
        )
    if missing_skip_reason > 0:
        unmet.append(f"health: missing_skip_reason_count={missing_skip_reason} > 0")
    if user_failure_count > 0:
        unmet.append(f"health: user_failure_count={user_failure_count} > 0")
    if non_free_tier > 0:
        unmet.append(f"$0: non_free_tier_count={non_free_tier} > 0")
    if quota_breached:
        unmet.append("$0: quota_breached=True")

    if disagreements_with_m5 < MIN_DISAGREEMENTS_WITH_M5:
        unmet.append(
            f"outcome: {disagreements_with_m5} < {MIN_DISAGREEMENTS_WITH_M5} "
            "disagreements meeting M5 sample floors"
        )
    elif not outcome_evidence_present:
        unmet.append("outcome: no M5 outcome metrics available for disagreements")
    elif not outcome_non_regression:
        unmet.append("outcome: regression detected in success rate, tool validity, or retry rate")
    elif not outcome_improved:
        unmet.append("outcome: no primary improvement threshold met on M5-covered disagreements")

    if not privacy_and_docs_reviewed:
        unmet.append("privacy/docs: criterion 4 review not confirmed")

    coverage_met = (
        total >= MIN_DECISIONS
        and calendar_days >= MIN_CALENDAR_DAYS
        and agentic >= MIN_AGENTIC_DECISIONS
        and non_tool >= MIN_NON_TOOL_DECISIONS
    )
    health_met = (
        eligible_calls > 0
        and valid_rate >= MIN_VALID_SIGNAL_RATE
        and missing_skip_reason == 0
        and user_failure_count == 0
        and non_free_tier == 0
        and not quota_breached
    )
    outcome_met = (
        disagreements_with_m5 >= MIN_DISAGREEMENTS_WITH_M5 and outcome_non_reg_and_improved
    )
    criteria_1_to_3_met = coverage_met and health_met and outcome_met

    return PromotionCriteriaReport(
        total_decisions=total,
        eligible_decision_calls=eligible_calls,
        non_shadow_skipped_count=non_shadow_skipped,
        calendar_days=round(calendar_days, 4),
        agentic_decisions=agentic,
        non_tool_decisions=non_tool,
        workload_source=_detect_workload_source(multi_candidate),
        valid_signal_count=valid_signals,
        valid_signal_rate=round(valid_rate, 6),
        cache_hit_count=cache_hits,
        missing_skip_reason_count=missing_skip_reason,
        skip_reason_counts=dict(sorted(skip_counts.items())),
        model_used_counts=dict(sorted(model_used_counts.items())),
        quota_fallback_used_count=fallback_used,
        non_free_tier_count=non_free_tier,
        user_failure_count=user_failure_count,
        quota_breached=quota_breached,
        disagreement_count=disagreements,
        disagreement_with_m5_count=disagreements_with_m5,
        outcome_mean_cost_reduction=(
            round(mean_cost_red, 6) if mean_cost_red is not None else None
        ),
        outcome_mean_latency_improvement=(
            round(mean_lat_imp, 6) if mean_lat_imp is not None else None
        ),
        outcome_success_rate_delta=round(mean_succ, 6) if mean_succ is not None else None,
        outcome_tool_validity_delta=round(mean_tool, 6) if mean_tool is not None else None,
        outcome_retry_rate_delta=round(mean_retry, 6) if mean_retry is not None else None,
        outcome_non_regression=outcome_non_regression,
        outcome_improved=outcome_improved,
        coverage_met=coverage_met,
        health_and_zero_cost_met=health_met,
        outcome_met=outcome_met,
        privacy_and_docs_reviewed=privacy_and_docs_reviewed,
        criteria_1_to_3_met=criteria_1_to_3_met,
        unmet_criteria=tuple(unmet),
        all_met=criteria_1_to_3_met and privacy_and_docs_reviewed,
    )


def replay_candidate_setting(
    samples: Sequence[ShadowDecisionSample],
    *,
    selection_policy: SelectionPolicy,
    max_weight_adjustment: float,
    near_tie_margin: float,
    primary_outcome: PrimaryOutcome = "cost_reduction",
    outcomes: Mapping[str, ObservedModelOutcome] | None = None,
) -> GridPointResult:
    """Replay ``samples`` for a single policy/magnitude/margin grid point."""
    outcome_map = outcomes or {}
    pairs = [
        (
            sample,
            _score_sample(
                sample,
                selection_policy=selection_policy,
                max_weight_adjustment=max_weight_adjustment,
                near_tie_margin=near_tie_margin,
            ),
        )
        for sample in samples
    ]
    overall = _compute_slice_metrics(
        "all",
        pairs,
        outcomes=outcome_map,
        primary_outcome=primary_outcome,
    )
    by_workload: dict[str, WorkloadMetrics] = {}
    for wl in ("agentic_tool", "non_tool_chat", "other"):
        wl_pairs = [(s, m) for s, m in pairs if classify_sample_workload(s) == wl]
        if wl_pairs:
            by_workload[wl] = _compute_slice_metrics(
                wl,
                wl_pairs,
                outcomes=outcome_map,
                primary_outcome=primary_outcome,
            )

    qualifies = overall.guardrails_passed and overall.objective_met
    return GridPointResult(
        selection_policy=selection_policy,
        max_weight_adjustment=max_weight_adjustment,
        near_tie_margin=near_tie_margin,
        overall=overall,
        by_workload=by_workload,
        qualifies=qualifies,
    )


def calibrate_shadow_samples(
    samples: Sequence[ShadowDecisionSample],
    config: CalibrationConfig | None = None,
    *,
    outcomes: Mapping[str, ObservedModelOutcome] | None = None,
) -> CalibrationReport:
    """Run spec §12.1 offline grid calibration and pick the smallest qualifying setting.

    Never claims ``qualifying_candidate_found`` unless:
    - M5 outcome evidence backs the disagreement guardrails (not vacuous), AND
    - a separate chronological validation split is used and also qualifies.
    """
    cfg = config or CalibrationConfig()
    shadow_samples = [s for s in samples if s.advisory.mode == "shadow"]
    non_shadow_skipped = len(samples) - len(shadow_samples)
    ordered = sorted(shadow_samples, key=lambda s: _ensure_utc(s.recorded_at))
    limitations: list[str] = [CALIBRATION_LIMITATION]
    if non_shadow_skipped > 0:
        limitations.append(
            f"Excluded {non_shadow_skipped} non-shadow record(s) whose advisory.mode != 'shadow'."
        )

    if not ordered:
        return CalibrationReport(
            selection_policy=cfg.selection_policy,
            primary_outcome=cfg.primary_outcome,
            total_samples=0,
            non_shadow_skipped_count=non_shadow_skipped,
            calibration_samples=0,
            validation_samples=0,
            validation_split_used=False,
            workload_source="none",
            grid_results=(),
            selected_magnitude=None,
            selected_near_tie_margin=None,
            recommendation="stay_shadow",
            reason="No shadow samples supplied; no value qualifies.",
            limitations=tuple(limitations),
        )

    split_idx = int(len(ordered) * (1.0 - cfg.validation_split_ratio))
    val_count = len(ordered) - split_idx
    if (
        cfg.validation_split_ratio > 0.0
        and val_count >= cfg.min_validation_samples
        and split_idx > 0
    ):
        cal_samples = ordered[:split_idx]
        val_samples = ordered[split_idx:]
        use_val = True
    else:
        cal_samples = ordered
        val_samples = []
        use_val = False
        limitations.append(
            "Validation split was not used because sample count was below the split minimum "
            "or validation_split_ratio was 0; in-sample matches cannot justify promotion."
        )

    margins = (
        tuple(sorted(set(cfg.near_tie_margin_grid)))
        if cfg.selection_policy == "quality_first"
        else (0.0,)
    )
    magnitudes = tuple(sorted(set(cfg.magnitude_grid)))

    results: list[GridPointResult] = []
    for mag in magnitudes:
        for margin in margins:
            cal_res = replay_candidate_setting(
                cal_samples,
                selection_policy=cfg.selection_policy,
                max_weight_adjustment=mag,
                near_tie_margin=margin,
                primary_outcome=cfg.primary_outcome,
                outcomes=outcomes,
            )
            val_ok: bool | None = None
            if use_val:
                val_res = replay_candidate_setting(
                    val_samples,
                    selection_policy=cfg.selection_policy,
                    max_weight_adjustment=mag,
                    near_tie_margin=margin,
                    primary_outcome=cfg.primary_outcome,
                    outcomes=outcomes,
                )
                val_ok = val_res.qualifies
                cal_res = cal_res.model_copy(update={"validation_qualifies": val_ok})
            results.append(cal_res)

    in_sample_qualifying = [r for r in results if r.qualifies]
    if not in_sample_qualifying:
        return CalibrationReport(
            selection_policy=cfg.selection_policy,
            primary_outcome=cfg.primary_outcome,
            total_samples=len(ordered),
            non_shadow_skipped_count=non_shadow_skipped,
            calibration_samples=len(cal_samples),
            validation_samples=len(val_samples),
            validation_split_used=use_val,
            workload_source=_detect_workload_source(ordered),
            grid_results=tuple(results),
            selected_magnitude=None,
            selected_near_tie_margin=None,
            recommendation="stay_shadow",
            reason=(
                "No value in the pre-declared grid met the objective and M5 outcome guardrails."
            ),
            limitations=tuple(limitations),
        )

    if not use_val:
        return CalibrationReport(
            selection_policy=cfg.selection_policy,
            primary_outcome=cfg.primary_outcome,
            total_samples=len(ordered),
            non_shadow_skipped_count=non_shadow_skipped,
            calibration_samples=len(cal_samples),
            validation_samples=0,
            validation_split_used=False,
            workload_source=_detect_workload_source(ordered),
            grid_results=tuple(results),
            selected_magnitude=None,
            selected_near_tie_margin=None,
            recommendation="insufficient_evidence",
            reason=(
                "In-sample grid points met the objective and guardrails, but no separate "
                "validation split was used (spec §12.1 item 3)."
            ),
            limitations=tuple(limitations),
        )

    validated = [r for r in in_sample_qualifying if r.validation_qualifies is True]
    if not validated:
        return CalibrationReport(
            selection_policy=cfg.selection_policy,
            primary_outcome=cfg.primary_outcome,
            total_samples=len(ordered),
            non_shadow_skipped_count=non_shadow_skipped,
            calibration_samples=len(cal_samples),
            validation_samples=len(val_samples),
            validation_split_used=True,
            workload_source=_detect_workload_source(ordered),
            grid_results=tuple(results),
            selected_magnitude=None,
            selected_near_tie_margin=None,
            recommendation="stay_shadow",
            reason="No calibration-qualifying value also qualified on the validation split.",
            limitations=tuple(limitations),
        )

    chosen = min(validated, key=lambda r: (r.max_weight_adjustment, r.near_tie_margin))
    return CalibrationReport(
        selection_policy=cfg.selection_policy,
        primary_outcome=cfg.primary_outcome,
        total_samples=len(ordered),
        non_shadow_skipped_count=non_shadow_skipped,
        calibration_samples=len(cal_samples),
        validation_samples=len(val_samples),
        validation_split_used=True,
        workload_source=_detect_workload_source(ordered),
        grid_results=tuple(results),
        selected_magnitude=chosen.max_weight_adjustment,
        selected_near_tie_margin=(
            chosen.near_tie_margin if cfg.selection_policy == "quality_first" else None
        ),
        recommendation="qualifying_candidate_found",
        reason=(
            f"Smallest validated qualifying setting: "
            f"max_weight_adjustment={chosen.max_weight_adjustment}"
            + (
                f", near_tie_margin={chosen.near_tie_margin}"
                if cfg.selection_policy == "quality_first"
                else ""
            )
            + "."
        ),
        limitations=tuple(limitations),
    )


def _sample_from_routing_log(raw: Mapping[str, Any]) -> ShadowDecisionSample | None:
    """Parse a full ``JsonFormatter`` ``routing_decision`` record if shadow advisory data exists.

    Rejects unknown top-level fields (preventing content-bearing log lines from
    being accepted) and rejects non-shadow records (``advisory.mode != "shadow"``)
    because active-mode logs carry adjusted weights and scores rather than
    baseline scoring inputs.
    """
    if not set(raw.keys()).issubset(_ALLOWED_ROUTING_LOG_KEYS):
        return None
    advisory_raw = raw.get("advisory")
    if advisory_raw is None:
        return None
    advisory = AdvisoryDecisionRecord.model_validate(advisory_raw)
    if advisory.mode != "shadow":
        return None
    cost_by_model = {adj.model: adj.cost_prior for adj in advisory.score_adjustments}
    weights = RoutingWeights.model_validate(raw["weights"])
    candidates_raw = raw["candidates"]
    candidates = tuple(
        CandidateSnapshot(
            model=str(c["model"]),
            components={str(k): float(v) for k, v in dict(c["components"]).items()},
            multiplier=float(dict(c.get("observed") or {}).get("multiplier", 1.0)),
            baseline_score=float(c["score"]),
            cost_prior=cost_by_model.get(str(c["model"])),
        )
        for c in candidates_raw
    )
    ts_raw = raw.get("timestamp")
    recorded_at = (
        datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
        if ts_raw is not None
        else datetime.now(tz=UTC)
    )
    return ShadowDecisionSample(
        recorded_at=recorded_at,
        weights=weights,
        candidates=candidates,
        advisory=advisory,
    )


def load_shadow_samples_jsonl(path: Path) -> tuple[list[ShadowDecisionSample], int]:
    """Load content-free shadow samples from a JSONL file.

    Returns ``(samples, skipped_rows)``. Malformed lines, non-shadow records,
    and records carrying unexpected content fields fail validation and are
    counted without logging their raw text.
    """
    samples: list[ShadowDecisionSample] = []
    skipped = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                raw: Any = json.loads(text)
                if not isinstance(raw, dict):
                    skipped += 1
                    continue
                if "candidates" in raw and "weights" in raw and "advisory" in raw:
                    if "recorded_at" in raw:
                        sample = ShadowDecisionSample.model_validate(raw)
                        if sample.advisory.mode != "shadow":
                            skipped += 1
                        else:
                            samples.append(sample)
                    else:
                        parsed = _sample_from_routing_log(raw)
                        if parsed is not None:
                            samples.append(parsed)
                        else:
                            skipped += 1
                else:
                    skipped += 1
            except (json.JSONDecodeError, KeyError, TypeError, ValueError, ValidationError):
                skipped += 1
    return samples, skipped


def load_outcomes_json(path: Path) -> dict[str, ObservedModelOutcome]:
    """Load a JSON object mapping model id to :class:`ObservedModelOutcome`."""
    raw: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("outcomes JSON must be a mapping of model id to outcome object")
    outcomes: dict[str, ObservedModelOutcome] = {}
    for model_id, entry in raw.items():
        if isinstance(entry, dict) and "model" not in entry:
            entry = {**entry, "model": str(model_id)}
        outcomes[str(model_id)] = ObservedModelOutcome.model_validate(entry)
    return outcomes


def main(argv: Sequence[str] | None = None) -> int:
    """Read-only CLI entry point for offline shadow evaluation and calibration."""
    parser = argparse.ArgumentParser(
        description="Offline shadow-evaluation and calibration replay (M8, spec §§12-12.1)."
    )
    parser.add_argument(
        "--logs", type=Path, required=True, help="JSONL file of shadow routing_decision logs."
    )
    parser.add_argument(
        "--outcomes",
        type=Path,
        default=None,
        help="Optional JSON file mapping model id to ObservedModelOutcome.",
    )
    parser.add_argument(
        "--user-failures",
        type=int,
        default=None,
        help="Observed count of user-request failures attributable to the advisory stage.",
    )
    parser.add_argument(
        "--quota-breached",
        choices=("true", "false"),
        default=None,
        help="Whether any advisory quota dimension breached its verified free-tier limit.",
    )
    parser.add_argument(
        "--privacy-docs-reviewed",
        action="store_true",
        help="Confirm criterion 4 manual privacy and documentation review.",
    )
    parser.add_argument(
        "--policy",
        choices=("cheapest_adequate", "quality_first"),
        default="cheapest_adequate",
    )
    parser.add_argument(
        "--primary-outcome",
        choices=("cost_reduction", "latency", "success_rate", "tool_validity"),
        default="cost_reduction",
    )
    args = parser.parse_args(argv)
    if not args.logs.is_file():
        print(f"error: log file not found: {args.logs}", file=sys.stderr)
        return 2

    samples, skipped = load_shadow_samples_jsonl(args.logs)
    missing_inputs: list[str] = []
    outcomes: dict[str, ObservedModelOutcome] | None = None
    if args.outcomes is not None:
        if not args.outcomes.is_file():
            print(f"error: outcomes file not found: {args.outcomes}", file=sys.stderr)
            return 2
        outcomes = load_outcomes_json(args.outcomes)
    else:
        missing_inputs.append("--outcomes")
    if args.user_failures is None:
        missing_inputs.append("--user-failures")
    if args.quota_breached is None:
        missing_inputs.append("--quota-breached")

    if missing_inputs:
        payload: dict[str, Any] = {
            "status": "insufficient_evidence",
            "reason": (
                "Cannot evaluate promotion criteria without explicit operator evidence inputs."
            ),
            "missing_inputs": missing_inputs,
            "skipped_rows": skipped,
            "loaded_shadow_samples": len(samples),
        }
        print(json.dumps(payload, indent=2))
        return 0

    promotion = evaluate_promotion_criteria(
        samples,
        outcomes=outcomes,
        user_failure_count=args.user_failures,
        quota_breached=(args.quota_breached == "true"),
        privacy_and_docs_reviewed=args.privacy_docs_reviewed,
    )
    calibration = calibrate_shadow_samples(
        samples,
        CalibrationConfig(
            selection_policy=args.policy,
            primary_outcome=args.primary_outcome,
        ),
        outcomes=outcomes,
    )
    payload = {
        "status": "evaluated",
        "skipped_rows": skipped,
        "promotion": promotion.model_dump(mode="json"),
        "calibration": calibration.model_dump(mode="json"),
    }
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
