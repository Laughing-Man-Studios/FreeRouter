"""Unit tests for M8 offline shadow-evaluation and calibration replay (spec §§12–12.1).

NOTE: All samples in this file are SYNTHETIC FIXTURES verifying the offline
replay tooling (Scenario 16). They are NOT live shadow-mode evidence and do NOT
represent calibrated production values.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from free_router.advisory.calibration import (
    DEFAULT_MAGNITUDE_GRID,
    DEFAULT_NEAR_TIE_MARGIN_GRID,
    CalibrationConfig,
    CandidateSnapshot,
    ObservedModelOutcome,
    ShadowDecisionSample,
    calibrate_shadow_samples,
    evaluate_promotion_criteria,
    load_shadow_samples_jsonl,
    replay_candidate_setting,
)
from free_router.advisory.scoring import (
    AdvisoryDecisionRecord,
    AdvisoryQuestionRecord,
    AdvisoryScoreAdjustment,
)
from free_router.advisory.types import AdvisorySkipReason
from free_router.core.config import RoutingWeights


def _make_sample(
    index: int,
    *,
    task: str = "chat_summarization",
    difficulty_label: str = "1",
    deep_label: str = "no",
    base_weights: RoutingWeights | None = None,
    candidates: tuple[CandidateSnapshot, ...] | None = None,
    hypothetical_selected: str | None = "cheap",
    baseline_selected: str = "strong",
    cache_hit: bool = False,
    model_used: str = "gemini-decision-2",
    quota_fallback_used: bool = False,
    skip_reason: AdvisorySkipReason | None = None,
    recorded_at: datetime | None = None,
) -> ShadowDecisionSample:
    weights = base_weights or RoutingWeights(
        quality=0.60, tool_support=0.30, latency=0.10, cost=0.30
    )
    cands = candidates or (
        CandidateSnapshot(
            model="strong",
            components={"quality": 0.90, "tool_support": 1.0, "latency": 0.70},
            baseline_score=0.91,
            cost_prior=1.0,
        ),
        CandidateSnapshot(
            model="cheap",
            components={"quality": 0.70, "tool_support": 1.0, "latency": 0.90},
            baseline_score=0.81,
            cost_prior=0.2,
        ),
    )
    questions = (
        ()
        if skip_reason is not None
        else (
            AdvisoryQuestionRecord(
                question_id="task_type",
                option_probabilities={task: 1.0},
                confidence=1.0,
            ),
            AdvisoryQuestionRecord(
                question_id="difficulty",
                option_probabilities={difficulty_label: 1.0},
                confidence=1.0,
            ),
            AdvisoryQuestionRecord(
                question_id="deep_reasoning_needed",
                option_probabilities={deep_label: 1.0},
                confidence=1.0,
            ),
        )
    )
    advisory = AdvisoryDecisionRecord(
        mode="shadow",
        status="skipped" if skip_reason is not None else "shadowed",
        skip_reason=skip_reason,
        question_set_version="v1",
        questions=questions,
        signals_applied=False,
        score_adjustments=tuple(
            AdvisoryScoreAdjustment(
                model=c.model,
                cost_prior=c.cost_prior,
                baseline_score=c.baseline_score,
                adjusted_score=c.baseline_score,
                delta=0.0,
            )
            for c in cands
        ),
        baseline_selected=baseline_selected,
        hypothetical_selected=None if skip_reason is not None else hypothetical_selected,
        selected=baseline_selected,
        cache_hit=cache_hit,
        selection_policy="cheapest_adequate",
        model_used=model_used,
        quota_fallback_used=quota_fallback_used,
    )
    ts = recorded_at or (datetime(2027, 1, 1, tzinfo=UTC) + timedelta(hours=index))
    return ShadowDecisionSample(
        recorded_at=ts,
        weights=weights,
        candidates=cands,
        advisory=advisory,
    )


def test_empty_corpus_reports_unmet_criteria_and_stays_shadow() -> None:
    promotion = evaluate_promotion_criteria([])
    assert not promotion.all_met
    assert not promotion.coverage_met
    assert not promotion.health_and_zero_cost_met
    assert not promotion.outcome_met
    assert promotion.total_decisions == 0
    assert promotion.unmet_criteria

    cal = calibrate_shadow_samples([])
    assert cal.recommendation == "stay_shadow"
    assert cal.selected_magnitude is None
    assert cal.grid_results == ()


def test_grid_replay_selects_smallest_qualifying_magnitude_for_cheapest_adequate() -> None:
    samples = [_make_sample(i, task="chat_summarization", difficulty_label="1") for i in range(6)]
    outcomes = {
        "strong": ObservedModelOutcome(
            model="strong",
            success_rate=0.95,
            tool_success_rate=0.95,
            mean_latency_ms=1200.0,
            retry_rate=0.02,
            meets_sample_floor=True,
        ),
        "cheap": ObservedModelOutcome(
            model="cheap",
            success_rate=0.96,
            tool_success_rate=0.95,
            mean_latency_ms=900.0,
            retry_rate=0.02,
            meets_sample_floor=True,
        ),
    }

    report = calibrate_shadow_samples(
        samples,
        CalibrationConfig(
            selection_policy="cheapest_adequate",
            magnitude_grid=DEFAULT_MAGNITUDE_GRID,
            primary_outcome="cost_reduction",
            validation_split_ratio=0.0,
        ),
        outcomes=outcomes,
    )

    assert [r.max_weight_adjustment for r in report.grid_results] == list(DEFAULT_MAGNITUDE_GRID)
    # Zero magnitude must preserve baseline with zero disagreements.
    zero_pt = report.grid_results[0]
    assert zero_pt.max_weight_adjustment == 0.0
    assert zero_pt.overall.disagreement_count == 0
    assert not zero_pt.qualifies

    qualifying = [r.max_weight_adjustment for r in report.grid_results if r.qualifies]
    assert qualifying
    assert report.selected_magnitude == min(qualifying)
    assert report.recommendation == "qualifying_candidate_found"
    assert not report.validation_split_used


def test_guardrail_regression_blocks_promotion_and_returns_stay_shadow() -> None:
    samples = [_make_sample(i, task="coding", difficulty_label="1") for i in range(4)]
    regressing_outcomes = {
        "strong": ObservedModelOutcome(
            model="strong",
            success_rate=0.98,
            tool_success_rate=0.98,
            retry_rate=0.01,
            meets_sample_floor=True,
        ),
        "cheap": ObservedModelOutcome(
            model="cheap",
            success_rate=0.80,  # regression vs strong
            tool_success_rate=0.85,
            retry_rate=0.10,
            meets_sample_floor=True,
        ),
    }

    report = calibrate_shadow_samples(
        samples,
        CalibrationConfig(
            selection_policy="cheapest_adequate",
            primary_outcome="cost_reduction",
            validation_split_ratio=0.0,
        ),
        outcomes=regressing_outcomes,
    )

    assert report.recommendation == "stay_shadow"
    assert report.selected_magnitude is None


def test_quality_first_crosses_near_tie_margin_grid_separately() -> None:
    cands = (
        CandidateSnapshot(
            model="strong",
            components={"quality": 0.85, "tool_support": 1.0, "latency": 0.50},
            baseline_score=0.86,
            cost_prior=1.0,
        ),
        CandidateSnapshot(
            model="alt",
            components={"quality": 0.80, "tool_support": 1.0, "latency": 1.00},
            baseline_score=0.845,  # 0.015 below top -> inside 0.02 and 0.05, outside 0.0
            cost_prior=0.5,
        ),
    )
    samples = [
        _make_sample(i, task="extraction", difficulty_label="1", candidates=cands) for i in range(3)
    ]

    report = calibrate_shadow_samples(
        samples,
        CalibrationConfig(
            selection_policy="quality_first",
            magnitude_grid=DEFAULT_MAGNITUDE_GRID,
            near_tie_margin_grid=DEFAULT_NEAR_TIE_MARGIN_GRID,
            primary_outcome="cost_reduction",
            validation_split_ratio=0.0,
        ),
    )

    assert len(report.grid_results) == len(DEFAULT_MAGNITUDE_GRID) * len(
        DEFAULT_NEAR_TIE_MARGIN_GRID
    )
    # At margin 0.0 (exact ties only), alt cannot win despite high magnitude.
    exact_tie = replay_candidate_setting(
        samples,
        selection_policy="quality_first",
        max_weight_adjustment=0.5,
        near_tie_margin=0.0,
    )
    assert exact_tie.overall.disagreement_count == 0


def test_jsonl_loader_handles_routing_log_and_skips_malformed_or_content_rows(
    tmp_path: Path,
) -> None:
    log_file = tmp_path / "shadow.jsonl"
    sample = _make_sample(0)
    routing_log_line = {
        "timestamp": "2027-01-01T12:00:00Z",
        "event": "routing_decision",
        "weights": sample.weights.model_dump(mode="json"),
        "candidates": [
            {
                "model": c.model,
                "score": c.baseline_score,
                "components": c.components,
                "observed": {"multiplier": c.multiplier},
            }
            for c in sample.candidates
        ],
        "advisory": sample.advisory.model_dump(mode="json"),
    }
    bad_content_line = {
        **sample.model_dump(mode="json"),
        "prompt": "SECRET_SENTINEL_MUST_BE_REJECTED",
    }
    log_file.write_text(
        "\n".join(
            [
                json.dumps(routing_log_line),
                json.dumps(bad_content_line),
                "{not valid json",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    loaded, skipped = load_shadow_samples_jsonl(log_file)
    assert len(loaded) == 1
    assert skipped == 2
    assert loaded[0].candidates[0].cost_prior == 1.0
    assert loaded[0].candidates[1].cost_prior == 0.2
