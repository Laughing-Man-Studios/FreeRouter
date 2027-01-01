"""Unit tests for M8 offline shadow-evaluation and calibration replay (spec §§12–12.1).

NOTE: All samples in this file are SYNTHETIC FIXTURES verifying the offline
replay tooling (Scenario 16). They are NOT live shadow-mode evidence and do NOT
represent calibrated production values.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest

from free_router.advisory.calibration import (
    DEFAULT_MAGNITUDE_GRID,
    DEFAULT_NEAR_TIE_MARGIN_GRID,
    CalibrationConfig,
    CandidateSnapshot,
    ObservedModelOutcome,
    ShadowDecisionSample,
    _score_sample,
    calibrate_shadow_samples,
    classify_sample_workload,
    evaluate_promotion_criteria,
    load_outcomes_json,
    load_shadow_samples_jsonl,
    main,
    replay_candidate_setting,
)
from free_router.advisory.scoring import (
    AdvisoryDecisionRecord,
    AdvisoryQuestionRecord,
    AdvisoryScoreAdjustment,
    apply_advisory_scoring,
)
from free_router.advisory.types import AdvisorySkipReason, QuestionAnswer
from free_router.core.config import (
    AdvisoryConfig,
    Capabilities,
    CapabilityValue,
    ModelConfig,
    QuestionDefinition,
    QuestionSet,
    RoutingPrior,
    RoutingWeights,
)
from free_router.core.routing import ModelScore
from free_router.quota.dimensions import QuotaDimension


def _make_sample(
    index: int,
    *,
    mode: Literal["shadow", "active"] = "shadow",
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
    status: Literal["evaluated", "shadowed", "skipped"] | None = None,
    skip_reason: AdvisorySkipReason | None = None,
    workload_label: Literal["agentic_tool", "non_tool_chat", "other"] | None = None,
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
    resolved_status = status or ("skipped" if skip_reason is not None else "shadowed")
    questions = (
        ()
        if resolved_status == "skipped"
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
        mode=mode,
        status=resolved_status,
        skip_reason=skip_reason,
        question_set_version="v1",
        questions=questions,
        signals_applied=mode == "active",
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
        hypothetical_selected=None if resolved_status == "skipped" else hypothetical_selected,
        selected=baseline_selected,
        cache_hit=cache_hit,
        selection_policy="cheapest_adequate",
        model_used=model_used,
        quota_fallback_used=quota_fallback_used,
    )
    ts = recorded_at or (datetime(2027, 1, 1, tzinfo=UTC) + timedelta(hours=index * 2))
    return ShadowDecisionSample(
        recorded_at=ts,
        weights=weights,
        candidates=cands,
        advisory=advisory,
        workload_label=workload_label,
    )


def _good_outcomes() -> dict[str, ObservedModelOutcome]:
    return {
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


def test_empty_corpus_reports_unmet_criteria_and_stays_shadow() -> None:
    promotion = evaluate_promotion_criteria([])
    assert not promotion.all_met
    assert not promotion.criteria_1_to_3_met
    assert not promotion.coverage_met
    assert not promotion.health_and_zero_cost_met
    assert not promotion.outcome_met
    assert promotion.total_decisions == 0
    assert promotion.unmet_criteria

    cal = calibrate_shadow_samples([])
    assert cal.recommendation == "stay_shadow"
    assert cal.selected_magnitude is None
    assert cal.grid_results == ()


def test_promotion_criteria_rejects_regressing_corpus_and_accepts_meeting_corpus() -> None:
    # 100 samples spanning > 8 days, 50 agentic + 50 non-tool, 30 disagreements.
    samples = [
        _make_sample(
            i,
            task="agentic_tool_use" if i < 50 else "chat_summarization",
            workload_label="agentic_tool" if i < 50 else "non_tool_chat",
            hypothetical_selected="cheap" if i < 30 else "strong",
        )
        for i in range(100)
    ]

    regressing = {
        "strong": ObservedModelOutcome(
            model="strong",
            success_rate=0.98,
            tool_success_rate=0.97,
            retry_rate=0.01,
            meets_sample_floor=True,
        ),
        "cheap": ObservedModelOutcome(
            model="cheap",
            success_rate=0.80,
            tool_success_rate=0.80,
            retry_rate=0.10,
            meets_sample_floor=True,
        ),
    }
    bad = evaluate_promotion_criteria(samples, outcomes=regressing, privacy_and_docs_reviewed=True)
    assert bad.coverage_met
    assert bad.health_and_zero_cost_met
    assert not bad.outcome_non_regression
    assert not bad.outcome_met
    assert not bad.all_met

    good = evaluate_promotion_criteria(
        samples, outcomes=_good_outcomes(), privacy_and_docs_reviewed=False
    )
    assert good.criteria_1_to_3_met
    assert not good.all_met  # criterion 4 not yet confirmed

    good_reviewed = evaluate_promotion_criteria(
        samples, outcomes=_good_outcomes(), privacy_and_docs_reviewed=True
    )
    assert good_reviewed.all_met


def test_promotion_excludes_preadmission_skips_and_flags_missing_skip_reason() -> None:
    samples = [
        _make_sample(0, status="shadowed"),
        _make_sample(1, skip_reason=AdvisorySkipReason.CLIENT_DISABLED),
        _make_sample(2, skip_reason=AdvisorySkipReason.NO_USER_TEXT),
        _make_sample(3, status="skipped", skip_reason=None),
    ]
    report = evaluate_promotion_criteria(samples, outcomes=_good_outcomes())
    assert report.total_decisions == 4
    # Only samples 0 and 3 are eligible decision-model calls.
    assert report.eligible_decision_calls == 2
    assert report.valid_signal_count == 1
    assert report.valid_signal_rate == 0.5
    assert report.missing_skip_reason_count == 1
    assert not report.health_and_zero_cost_met


def test_grid_replay_requires_validation_split_and_outcome_evidence() -> None:
    samples = [_make_sample(i, task="chat_summarization", difficulty_label="1") for i in range(6)]

    # Without outcome evidence, guardrails must NOT pass vacuously.
    no_outcomes = calibrate_shadow_samples(
        samples,
        CalibrationConfig(
            selection_policy="cheapest_adequate",
            magnitude_grid=DEFAULT_MAGNITUDE_GRID,
            primary_outcome="cost_reduction",
            validation_split_ratio=0.0,
        ),
    )
    assert no_outcomes.recommendation == "stay_shadow"
    assert no_outcomes.selected_magnitude is None
    assert all(not r.overall.guardrails_passed for r in no_outcomes.grid_results)

    # With outcomes but no validation split -> insufficient_evidence.
    no_val = calibrate_shadow_samples(
        samples,
        CalibrationConfig(
            selection_policy="cheapest_adequate",
            magnitude_grid=DEFAULT_MAGNITUDE_GRID,
            primary_outcome="cost_reduction",
            validation_split_ratio=0.0,
        ),
        outcomes=_good_outcomes(),
    )
    assert no_val.recommendation == "insufficient_evidence"
    assert no_val.selected_magnitude is None
    assert not no_val.validation_split_used

    # With enough samples for a separate validation split -> picks smallest validated setting.
    split_samples = [
        _make_sample(i, task="chat_summarization", difficulty_label="1") for i in range(40)
    ]
    validated = calibrate_shadow_samples(
        split_samples,
        CalibrationConfig(
            selection_policy="cheapest_adequate",
            magnitude_grid=DEFAULT_MAGNITUDE_GRID,
            primary_outcome="cost_reduction",
            validation_split_ratio=0.3,
            min_validation_samples=10,
        ),
        outcomes=_good_outcomes(),
    )
    assert validated.validation_split_used
    qualifying = [
        r.max_weight_adjustment
        for r in validated.grid_results
        if r.qualifies and r.validation_qualifies is True
    ]
    assert qualifying
    assert validated.selected_magnitude == min(qualifying)
    assert validated.recommendation == "qualifying_candidate_found"


def test_validation_split_rejects_overfit_setting() -> None:
    # Calibration half: simple -> cheap wins and improves cost.
    # Validation half: demanding -> cheap does NOT beat strong (0 disagreements -> objective unmet).
    samples = [
        _make_sample(
            i,
            task="chat_summarization" if i < 25 else "coding",
            difficulty_label="1" if i < 25 else "5",
            deep_label="no" if i < 25 else "yes",
        )
        for i in range(40)
    ]
    report = calibrate_shadow_samples(
        samples,
        CalibrationConfig(
            selection_policy="cheapest_adequate",
            magnitude_grid=DEFAULT_MAGNITUDE_GRID,
            primary_outcome="cost_reduction",
            validation_split_ratio=0.3,
            min_validation_samples=10,
        ),
        outcomes=_good_outcomes(),
    )
    assert report.validation_split_used
    assert report.recommendation == "stay_shadow"
    assert report.selected_magnitude is None


def test_operator_workload_label_overrides_advisory_proxy() -> None:
    sample = _make_sample(0, task="chat_summarization", workload_label="agentic_tool")
    assert classify_sample_workload(sample) == "agentic_tool"
    report = evaluate_promotion_criteria([sample])
    assert report.workload_source == "operator"
    assert report.agentic_decisions == 1
    assert report.non_tool_decisions == 0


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
            baseline_score=0.845,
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
    exact_tie = replay_candidate_setting(
        samples,
        selection_policy="quality_first",
        max_weight_adjustment=0.5,
        near_tie_margin=0.0,
    )
    assert exact_tie.overall.disagreement_count == 0


def test_jsonl_loader_rejects_active_mode_and_content_bearing_routing_logs(
    tmp_path: Path,
) -> None:
    log_file = tmp_path / "shadow.jsonl"
    shadow = _make_sample(0, mode="shadow")
    active = _make_sample(1, mode="active")

    def _to_log_line(
        s: ShadowDecisionSample, extra: dict[str, str] | None = None
    ) -> dict[str, object]:
        line: dict[str, object] = {
            "timestamp": "2027-01-01T12:00:00Z",
            "event": "routing_decision",
            "weights": s.weights.model_dump(mode="json"),
            "candidates": [
                {
                    "model": c.model,
                    "score": c.baseline_score,
                    "components": c.components,
                    "observed": {"multiplier": c.multiplier},
                }
                for c in s.candidates
            ],
            "advisory": s.advisory.model_dump(mode="json"),
        }
        if extra:
            line.update(extra)
        return line

    log_file.write_text(
        "\n".join(
            [
                json.dumps(_to_log_line(shadow)),
                json.dumps(_to_log_line(active)),
                json.dumps(_to_log_line(shadow, {"prompt": "SECRET_SENTINEL"})),
                json.dumps(active.model_dump(mode="json")),
                "{not valid json",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    loaded, skipped = load_shadow_samples_jsonl(log_file)
    assert len(loaded) == 1
    assert loaded[0].advisory.mode == "shadow"
    assert skipped == 4


def test_replay_matches_live_apply_advisory_scoring() -> None:
    caps = Capabilities(
        context_window=CapabilityValue[int](
            value=128000,
            provenance="published",
            source="https://example.test/docs, retrieved 2027-01-01",
        ),
        supports_streaming=CapabilityValue[bool](
            value=True, provenance="measured", source="test, 2027-01-01"
        ),
        supports_tools=CapabilityValue[bool](value=True, provenance="assumed"),
        supports_vision=CapabilityValue[bool](value=False, provenance="assumed"),
        supports_json_schema=CapabilityValue[bool](value=False, provenance="assumed"),
    )
    strong_cfg = ModelConfig(
        id="strong",
        provider="google",
        provider_id="strong",
        capabilities=caps,
        routing=RoutingPrior(quality=90, latency_ms=1500, cost=1.0),
    )
    cheap_cfg = ModelConfig(
        id="cheap",
        provider="google",
        provider_id="cheap",
        capabilities=caps,
        routing=RoutingPrior(quality=70, latency_ms=500, cost=0.2),
    )
    base_weights = RoutingWeights(quality=0.60, tool_support=0.30, latency=0.10, cost=0.30)
    candidates_live = [
        (
            0,
            strong_cfg,
            ModelScore(
                total=0.91,
                base=0.91,
                multiplier=1.0,
                contributions={},
                components={"quality": 0.90, "tool_support": 1.0, "latency": 0.70},
            ),
        ),
        (
            1,
            cheap_cfg,
            ModelScore(
                total=0.81,
                base=0.81,
                multiplier=1.0,
                contributions={},
                components={"quality": 0.70, "tool_support": 1.0, "latency": 0.90},
            ),
        ),
    ]
    answers = (
        QuestionAnswer(
            question_id="task_type",
            option_probabilities={"chat_summarization": 1.0},
            confidence=1.0,
        ),
        QuestionAnswer(question_id="difficulty", option_probabilities={"1": 1.0}, confidence=1.0),
        QuestionAnswer(
            question_id="deep_reasoning_needed", option_probabilities={"no": 1.0}, confidence=1.0
        ),
    )
    sample = _make_sample(0, base_weights=base_weights)

    for mag in DEFAULT_MAGNITUDE_GRID:
        adv_cfg = AdvisoryConfig(
            provider="google",
            model="gemini-decision-2",
            selection_policy="cheapest_adequate",
            max_weight_adjustment=mag,
            quota=[
                QuotaDimension(
                    resource="requests",
                    limit=200,
                    window_seconds=60,
                    reset="rolling",
                    provenance="published",
                )
            ],
            question_set=QuestionSet(
                version="v1",
                questions=[
                    QuestionDefinition(
                        id="task_type",
                        prompt="Classify task.",
                        options=[
                            "coding",
                            "agentic_tool_use",
                            "chat_summarization",
                            "extraction",
                            "other",
                        ],
                    ),
                    QuestionDefinition(
                        id="difficulty",
                        prompt="Rate difficulty.",
                        options=["1", "2", "3", "4", "5"],
                    ),
                    QuestionDefinition(
                        id="deep_reasoning_needed",
                        prompt="Deep reasoning?",
                        options=["no", "yes"],
                    ),
                ],
            ),
        )
        live = apply_advisory_scoring(
            candidates_live,
            answers=answers,
            advisory_config=adv_cfg,
            base_weights=base_weights,
        )
        replayed = _score_sample(
            sample,
            selection_policy="cheapest_adequate",
            max_weight_adjustment=mag,
            near_tie_margin=0.02,
        )
        assert replayed == live.hypothetical_selected


def test_cli_reports_insufficient_evidence_when_operator_inputs_omitted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_file = tmp_path / "empty.jsonl"
    log_file.write_text("", encoding="utf-8")
    code = main(["--logs", str(log_file)])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "insufficient_evidence"
    assert set(out["missing_inputs"]) == {"--outcomes", "--user-failures", "--quota-breached"}


def test_cost_reduction_excludes_non_m5_covered_disagreements() -> None:
    cands_cheaper = (
        CandidateSnapshot(
            model="strong",
            components={"quality": 0.90, "tool_support": 1.0, "latency": 0.70},
            baseline_score=0.91,
            cost_prior=1.0,
        ),
        CandidateSnapshot(
            model="cheap_no_m5",
            components={"quality": 0.70, "tool_support": 1.0, "latency": 0.90},
            baseline_score=0.81,
            cost_prior=0.1,
        ),
    )
    samples = [
        _make_sample(
            i,
            candidates=cands_cheaper,
            baseline_selected="strong",
            hypothetical_selected="cheap_no_m5",
        )
        for i in range(25)
    ]
    # Only "strong" meets the M5 floor; "cheap_no_m5" does not.
    outcomes = {
        "strong": ObservedModelOutcome(
            model="strong",
            success_rate=0.95,
            tool_success_rate=0.95,
            retry_rate=0.02,
            meets_sample_floor=True,
        ),
        "cheap_no_m5": ObservedModelOutcome(
            model="cheap_no_m5",
            success_rate=0.99,
            tool_success_rate=0.99,
            retry_rate=0.0,
            meets_sample_floor=False,
        ),
    }
    report = evaluate_promotion_criteria(samples, outcomes=outcomes)
    assert report.disagreement_count == 25
    assert report.disagreement_with_m5_count == 0
    assert report.outcome_mean_cost_reduction is None
    assert not report.outcome_improved
    assert not report.outcome_met


def test_load_outcomes_json_and_cli_evaluated_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    samples = [
        _make_sample(
            i,
            task="agentic_tool_use" if i < 50 else "chat_summarization",
            workload_label="agentic_tool" if i < 50 else "non_tool_chat",
            hypothetical_selected="cheap" if i < 30 else "strong",
        )
        for i in range(100)
    ]
    log_file = tmp_path / "shadow.jsonl"
    log_file.write_text(
        "\n".join(json.dumps(s.model_dump(mode="json")) for s in samples) + "\n",
        encoding="utf-8",
    )
    outcomes_file = tmp_path / "outcomes.json"
    outcomes_file.write_text(
        json.dumps(
            {
                "strong": {
                    "success_rate": 0.95,
                    "tool_success_rate": 0.95,
                    "mean_latency_ms": 1200.0,
                    "retry_rate": 0.02,
                    "meets_sample_floor": True,
                },
                "cheap": {
                    "success_rate": 0.96,
                    "tool_success_rate": 0.95,
                    "mean_latency_ms": 900.0,
                    "retry_rate": 0.02,
                    "meets_sample_floor": True,
                },
            }
        ),
        encoding="utf-8",
    )
    loaded_outcomes = load_outcomes_json(outcomes_file)
    assert set(loaded_outcomes.keys()) == {"strong", "cheap"}
    assert loaded_outcomes["strong"].model == "strong"

    code = main(
        [
            "--logs",
            str(log_file),
            "--outcomes",
            str(outcomes_file),
            "--user-failures",
            "0",
            "--quota-breached",
            "false",
            "--privacy-docs-reviewed",
        ]
    )
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "evaluated"
    assert out["skipped_rows"] == 0
    assert out["promotion"]["all_met"] is True
    assert out["calibration"]["total_samples"] == 100
