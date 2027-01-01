"""Unit tests for v1 signal-to-weight mapping, cost priors, and bounded scoring (T144)."""

from __future__ import annotations

import math

import pytest

from free_router.advisory.scoring import (
    apply_advisory_scoring,
    compute_v1_weight_adjustments,
    cost_component,
)
from free_router.advisory.types import QuestionAnswer
from free_router.core.config import (
    AdvisoryConfig,
    Capabilities,
    CapabilityValue,
    ConfigError,
    ModelConfig,
    QuestionDefinition,
    QuestionSet,
    RoutingPrior,
    RoutingWeights,
)
from free_router.core.routing import ModelScore
from free_router.core.telemetry import ObservedEstimate
from free_router.quota.dimensions import DimensionResource, Provenance, QuotaDimension, WindowReset


def _question_set_v1(*, extra: bool = False, version: str = "v1") -> QuestionSet:
    questions = [
        QuestionDefinition(
            id="task_type",
            prompt="Classify the task type.",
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
            prompt="Rate difficulty 1-5.",
            options=["1", "2", "3", "4", "5"],
        ),
        QuestionDefinition(
            id="deep_reasoning_needed",
            prompt="Is deep reasoning needed?",
            options=["no", "yes"],
        ),
    ]
    if extra:
        questions.append(
            QuestionDefinition(
                id="future_signal",
                prompt="Future signal ignored in v1.",
                options=["low", "high"],
            )
        )
    return QuestionSet(version=version, questions=questions)


def _advisory_config(
    *,
    mode: str = "active",
    selection_policy: str = "cheapest_adequate",
    max_weight_adjustment: float = 0.2,
    near_tie_margin: float = 0.02,
    extra_question: bool = False,
    question_set_version: str = "v1",
) -> AdvisoryConfig:
    return AdvisoryConfig(
        provider="google",
        model="gemini-decision-2",
        mode=mode,  # type: ignore[arg-type]
        selection_policy=selection_policy,  # type: ignore[arg-type]
        quota=[
            QuotaDimension(
                resource=DimensionResource.REQUESTS,
                limit=200,
                window_seconds=60,
                reset=WindowReset.ROLLING,
                provenance=Provenance.PUBLISHED,
            )
        ],
        question_set=_question_set_v1(extra=extra_question, version=question_set_version),
        max_weight_adjustment=max_weight_adjustment,
        near_tie_margin=near_tie_margin,
    )


def _model(
    model_id: str,
    *,
    quality: int,
    latency_ms: int = 500,
    cost: float | None = 1.0,
) -> ModelConfig:
    return ModelConfig(
        id=model_id,
        provider="google",
        provider_id=model_id,
        quota=[
            QuotaDimension(
                resource=DimensionResource.REQUESTS,
                limit=100,
                window_seconds=60,
                reset=WindowReset.ROLLING,
                provenance=Provenance.PUBLISHED,
            )
        ],
        capabilities=Capabilities(
            context_window=CapabilityValue[int](value=128000, provenance="published", source="doc"),
            supports_streaming=CapabilityValue[bool](
                value=True, provenance="published", source="doc"
            ),
            supports_tools=CapabilityValue[bool](value=True, provenance="published", source="doc"),
            supports_vision=CapabilityValue[bool](
                value=False, provenance="published", source="doc"
            ),
            supports_json_schema=CapabilityValue[bool](
                value=True, provenance="published", source="doc"
            ),
        ),
        routing=RoutingPrior(quality=quality, latency_ms=latency_ms, cost=cost),
    )


def _baseline_score(
    *,
    total: float,
    quality: float = 0.8,
    tool_support: float = 1.0,
    latency: float = 0.9,
    multiplier: float = 1.0,
    observed: ObservedEstimate | None = None,
) -> ModelScore:
    return ModelScore(
        total=total,
        base=total / multiplier if multiplier else total,
        multiplier=multiplier,
        contributions={"quality": 0.4, "tool_support": 0.3, "latency": 0.1},
        components={"quality": quality, "tool_support": tool_support, "latency": latency},
        observed=observed,
    )


def _answers(
    *,
    difficulty: dict[str, float],
    deep_yes: float,
    task_type: dict[str, float],
    confidence: float = 1.0,
    extra: bool = False,
) -> list[QuestionAnswer]:
    out = [
        QuestionAnswer(
            question_id="difficulty",
            option_probabilities=difficulty,
            confidence=confidence,
        ),
        QuestionAnswer(
            question_id="deep_reasoning_needed",
            option_probabilities={"no": 1.0 - deep_yes, "yes": deep_yes},
            confidence=confidence,
        ),
        QuestionAnswer(
            question_id="task_type",
            option_probabilities=task_type,
            confidence=confidence,
        ),
    ]
    if extra:
        out.append(
            QuestionAnswer(
                question_id="future_signal",
                option_probabilities={"low": 0.0, "high": 1.0},
                confidence=1.0,
            )
        )
    return out


def test_cost_component_orders_cheaper_prior_higher() -> None:
    assert cost_component(0.5) > cost_component(1.0) > cost_component(4.0)
    assert math.isclose(cost_component(1.0), 0.5)


@pytest.mark.parametrize("bad_cost", [None, 0.0, -1.0, math.nan, math.inf])
def test_cost_component_fails_closed_on_invalid_prior(bad_cost: float | None) -> None:
    with pytest.raises(ConfigError):
        cost_component(bad_cost)


def test_confidence_zero_neutralizes_all_weight_adjustments() -> None:
    base = RoutingWeights(quality=0.5, tool_support=0.2, latency=0.1, cost=0.2)
    ans = _answers(
        difficulty={"1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 1.0},
        deep_yes=1.0,
        task_type={
            "coding": 1.0,
            "agentic_tool_use": 0.0,
            "chat_summarization": 0.0,
            "extraction": 0.0,
            "other": 0.0,
        },
        confidence=0.0,
    )
    deltas, adjusted = compute_v1_weight_adjustments(
        ans,
        max_weight_adjustment=0.5,
        base_weights=base,
        selection_policy="cheapest_adequate",
    )
    assert deltas.quality == 0.0
    assert deltas.cost == 0.0
    assert deltas.tool_support == 0.0
    assert deltas.latency == 0.0
    assert adjusted.quality == base.quality
    assert adjusted.cost == base.cost


def test_demanding_and_simple_signals_move_quality_and_cost_in_opposite_directions() -> None:
    base = RoutingWeights(quality=0.5, tool_support=0.2, latency=0.1, cost=0.2)
    demanding = _answers(
        difficulty={"1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 1.0},
        deep_yes=1.0,
        task_type={
            "coding": 1.0,
            "agentic_tool_use": 0.0,
            "chat_summarization": 0.0,
            "extraction": 0.0,
            "other": 0.0,
        },
    )
    d_dem, _ = compute_v1_weight_adjustments(
        demanding,
        max_weight_adjustment=0.4,
        base_weights=base,
        selection_policy="cheapest_adequate",
    )
    assert d_dem.quality == pytest.approx(0.4)
    assert d_dem.cost == pytest.approx(-0.4)

    simple = _answers(
        difficulty={"1": 1.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 0.0},
        deep_yes=0.0,
        task_type={
            "coding": 0.0,
            "agentic_tool_use": 0.0,
            "chat_summarization": 1.0,
            "extraction": 0.0,
            "other": 0.0,
        },
    )
    d_sim, _ = compute_v1_weight_adjustments(
        simple,
        max_weight_adjustment=0.4,
        base_weights=base,
        selection_policy="cheapest_adequate",
    )
    assert d_sim.quality == pytest.approx(-0.4)
    assert d_sim.cost == pytest.approx(0.4)


def test_zero_base_weight_stays_zero() -> None:
    base = RoutingWeights(quality=0.7, tool_support=0.0, latency=0.0, cost=0.3)
    ans = _answers(
        difficulty={"1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 1.0},
        deep_yes=1.0,
        task_type={
            "coding": 1.0,
            "agentic_tool_use": 0.0,
            "chat_summarization": 0.0,
            "extraction": 0.0,
            "other": 0.0,
        },
    )
    _, adjusted = compute_v1_weight_adjustments(
        ans,
        max_weight_adjustment=0.3,
        base_weights=base,
        selection_policy="cheapest_adequate",
    )
    assert adjusted.tool_support == 0.0
    assert adjusted.latency == 0.0


def test_extra_future_questions_have_no_effect_in_v1() -> None:
    base = RoutingWeights(quality=0.5, tool_support=0.2, latency=0.1, cost=0.2)
    ans_base = _answers(
        difficulty={"1": 0.0, "2": 0.0, "3": 1.0, "4": 0.0, "5": 0.0},
        deep_yes=0.5,
        task_type={
            "coding": 0.0,
            "agentic_tool_use": 0.0,
            "chat_summarization": 0.0,
            "extraction": 0.0,
            "other": 1.0,
        },
    )
    ans_extra = _answers(
        difficulty={"1": 0.0, "2": 0.0, "3": 1.0, "4": 0.0, "5": 0.0},
        deep_yes=0.5,
        task_type={
            "coding": 0.0,
            "agentic_tool_use": 0.0,
            "chat_summarization": 0.0,
            "extraction": 0.0,
            "other": 1.0,
        },
        extra=True,
    )
    assert compute_v1_weight_adjustments(
        ans_base,
        max_weight_adjustment=0.2,
        base_weights=base,
        selection_policy="cheapest_adequate",
    ) == compute_v1_weight_adjustments(
        ans_extra,
        max_weight_adjustment=0.2,
        base_weights=base,
        selection_policy="cheapest_adequate",
    )


def test_m5_multiplier_preserved_and_scores_clamped() -> None:
    cfg = _advisory_config(max_weight_adjustment=0.2, selection_policy="quality_first")
    m1 = _model("m1", quality=90, cost=2.0)
    m2 = _model("m2", quality=80, cost=1.0)
    s1 = _baseline_score(total=0.45, quality=0.9, multiplier=0.5)
    s2 = _baseline_score(total=0.80, quality=0.8, multiplier=1.0)
    ans = _answers(
        difficulty={"1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 1.0},
        deep_yes=1.0,
        task_type={
            "coding": 1.0,
            "agentic_tool_use": 0.0,
            "chat_summarization": 0.0,
            "extraction": 0.0,
            "other": 0.0,
        },
    )
    result = apply_advisory_scoring(
        [(0, m1, s1), (1, m2, s2)],
        answers=ans,
        advisory_config=cfg,
        base_weights=RoutingWeights(quality=0.6, tool_support=0.3, latency=0.1),
    )
    for _, model, score in result.ranked:
        assert 0.0 <= score.total <= 1.0
        if model.id == "m1":
            assert score.multiplier == 0.5
        else:
            assert score.multiplier == 1.0
    # The declared cost prior is recorded even though quality_first ignores it.
    assert {a.model: a.cost_prior for a in result.score_adjustments} == {
        "m1": 2.0,
        "m2": 1.0,
    }


def test_zero_max_weight_adjustment_reproduces_baseline_scores_under_cheapest_adequate() -> None:
    """Spec §7: setting ``max_weight_adjustment`` to 0 yields no score change."""
    strong = _model("strong", quality=95, cost=10.0)
    cheap = _model("cheap", quality=60, cost=0.1)
    candidates = [
        (0, strong, _baseline_score(total=0.95, quality=0.95)),
        (1, cheap, _baseline_score(total=0.60, quality=0.60)),
    ]
    ans = _answers(
        difficulty={"1": 1.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 0.0},
        deep_yes=0.0,
        task_type={
            "coding": 0.0,
            "agentic_tool_use": 0.0,
            "chat_summarization": 1.0,
            "extraction": 0.0,
            "other": 0.0,
        },
    )
    result = apply_advisory_scoring(
        candidates,
        answers=ans,
        advisory_config=_advisory_config(max_weight_adjustment=0.0),
        base_weights=RoutingWeights(quality=0.5, tool_support=0.0, latency=0.0, cost=0.5),
    )
    assert result.signals_applied is False
    assert result.hypothetical_selected == "strong"
    assert {m.id: s.total for _, m, s in result.ranked} == {"strong": 0.95, "cheap": 0.60}
    assert result.weight_adjustments.quality == 0.0
    assert result.weight_adjustments.cost == 0.0
    assert all(a.delta == 0.0 for a in result.score_adjustments)
    assert {a.model: a.cost_prior for a in result.score_adjustments} == {
        "strong": 10.0,
        "cheap": 0.1,
    }


def test_non_v1_question_set_has_no_scoring_effect() -> None:
    """The v1 mapping is versioned: a non-v1 set must be neutral (spec §7)."""
    strong = _model("strong", quality=95, cost=10.0)
    cheap = _model("cheap", quality=60, cost=0.1)
    candidates = [
        (0, strong, _baseline_score(total=0.95, quality=0.95)),
        (1, cheap, _baseline_score(total=0.60, quality=0.60)),
    ]
    ans = _answers(
        difficulty={"1": 1.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 0.0},
        deep_yes=0.0,
        task_type={
            "coding": 0.0,
            "agentic_tool_use": 0.0,
            "chat_summarization": 1.0,
            "extraction": 0.0,
            "other": 0.0,
        },
    )
    result = apply_advisory_scoring(
        candidates,
        answers=ans,
        advisory_config=_advisory_config(max_weight_adjustment=0.5, question_set_version="v2"),
        base_weights=RoutingWeights(quality=0.5, tool_support=0.0, latency=0.0, cost=0.5),
    )
    assert result.signals_applied is False
    assert result.hypothetical_selected == "strong"
    assert {m.id: s.total for _, m, s in result.ranked} == {"strong": 0.95, "cheap": 0.60}
