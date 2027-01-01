"""Tests for cheapest_adequate vs quality_first selection policies (T145)."""

from __future__ import annotations

from free_router.advisory.scoring import apply_advisory_scoring
from free_router.advisory.types import QuestionAnswer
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
from free_router.quota.dimensions import DimensionResource, Provenance, QuotaDimension, WindowReset


def _cfg(
    *,
    selection_policy: str,
    max_weight_adjustment: float = 0.5,
    near_tie_margin: float = 0.02,
) -> AdvisoryConfig:
    return AdvisoryConfig(
        provider="google",
        model="gemini-decision-2",
        mode="active",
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
        max_weight_adjustment=max_weight_adjustment,
        near_tie_margin=near_tie_margin,
    )


def _model(model_id: str, *, quality: int, cost: float) -> ModelConfig:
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
        routing=RoutingPrior(quality=quality, latency_ms=500, cost=cost),
    )


def _score(total: float, quality: float, tool: float = 0.5, latency: float = 0.5) -> ModelScore:
    return ModelScore(
        total=total,
        base=total,
        multiplier=1.0,
        contributions={"quality": total, "tool_support": 0.0, "latency": 0.0},
        components={"quality": quality, "tool_support": tool, "latency": latency},
    )


def test_default_cheapest_adequate_prefers_cheaper_for_simple_and_stronger_for_demanding() -> None:
    cheap = _model("cheap-ember", quality=60, cost=0.1)
    strong = _model("strong-neon", quality=95, cost=10.0)
    weights = RoutingWeights(quality=0.5, tool_support=0.0, latency=0.0, cost=0.5)
    candidates = [
        (0, strong, _score(0.95, quality=0.95)),
        (1, cheap, _score(0.60, quality=0.60)),
    ]

    simple_answers = [
        QuestionAnswer(
            question_id="difficulty",
            option_probabilities={"1": 1.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 0.0},
            confidence=1.0,
        ),
        QuestionAnswer(
            question_id="deep_reasoning_needed",
            option_probabilities={"no": 1.0, "yes": 0.0},
            confidence=1.0,
        ),
        QuestionAnswer(
            question_id="task_type",
            option_probabilities={
                "coding": 0.0,
                "agentic_tool_use": 0.0,
                "chat_summarization": 1.0,
                "extraction": 0.0,
                "other": 0.0,
            },
            confidence=1.0,
        ),
    ]
    simple_result = apply_advisory_scoring(
        candidates,
        answers=simple_answers,
        advisory_config=_cfg(selection_policy="cheapest_adequate", max_weight_adjustment=0.5),
        base_weights=weights,
    )
    assert simple_result.hypothetical_selected == "cheap-ember"

    demanding_answers = [
        QuestionAnswer(
            question_id="difficulty",
            option_probabilities={"1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 1.0},
            confidence=1.0,
        ),
        QuestionAnswer(
            question_id="deep_reasoning_needed",
            option_probabilities={"no": 0.0, "yes": 1.0},
            confidence=1.0,
        ),
        QuestionAnswer(
            question_id="task_type",
            option_probabilities={
                "coding": 1.0,
                "agentic_tool_use": 0.0,
                "chat_summarization": 0.0,
                "extraction": 0.0,
                "other": 0.0,
            },
            confidence=1.0,
        ),
    ]
    demanding_result = apply_advisory_scoring(
        candidates,
        answers=demanding_answers,
        advisory_config=_cfg(selection_policy="cheapest_adequate", max_weight_adjustment=0.5),
        base_weights=weights,
    )
    assert demanding_result.hypothetical_selected == "strong-neon"


def test_quality_first_restricts_reordering_to_near_tie_band() -> None:
    m_top = _model("m-top", quality=90, cost=10.0)
    m_near = _model("m-near", quality=80, cost=0.1)
    m_far = _model("m-far", quality=60, cost=0.01)
    weights = RoutingWeights(quality=0.5, tool_support=0.5, latency=0.0, cost=0.9)
    # m_near has higher tool component so strong tool signal pushes it above m_top
    # inside the near-tie band; m_far is outside near_tie_margin=0.02 so it cannot win.
    candidates = [
        (0, m_top, _score(0.80, quality=0.90, tool=0.70)),
        (1, m_near, _score(0.79, quality=0.60, tool=0.98)),
        (2, m_far, _score(0.75, quality=0.50, tool=1.00)),
    ]
    answers = [
        QuestionAnswer(
            question_id="difficulty",
            option_probabilities={"1": 1.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 0.0},
            confidence=1.0,
        ),
        QuestionAnswer(
            question_id="deep_reasoning_needed",
            option_probabilities={"no": 1.0, "yes": 0.0},
            confidence=1.0,
        ),
        QuestionAnswer(
            question_id="task_type",
            option_probabilities={
                "coding": 1.0,
                "agentic_tool_use": 0.0,
                "chat_summarization": 0.0,
                "extraction": 0.0,
                "other": 0.0,
            },
            confidence=1.0,
        ),
    ]
    result = apply_advisory_scoring(
        candidates,
        answers=answers,
        advisory_config=_cfg(
            selection_policy="quality_first",
            max_weight_adjustment=0.5,
            near_tie_margin=0.02,
        ),
        base_weights=weights,
    )
    assert result.hypothetical_selected == "m-near"

    # With margin=0.0 only exact baseline ties may reorder -> m-top must win.
    exact_tie_result = apply_advisory_scoring(
        candidates,
        answers=answers,
        advisory_config=_cfg(
            selection_policy="quality_first",
            max_weight_adjustment=0.5,
            near_tie_margin=0.0,
        ),
        base_weights=weights,
    )
    assert exact_tie_result.hypothetical_selected == "m-top"
