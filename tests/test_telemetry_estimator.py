"""Tests for the EWMA estimator, EstimateState, and ObservedEstimate.

Covers:
- decay formula: zero elapsed -> alpha=1.0 - 0.5**0 = 0 -> observation unchanged when elapsed=0
- EstimateState.update across metrics: latency, TTFB, reliability, tool success, quota error
- sample counts and min_samples
- ObservedEstimate properties (has_reliability, has_latency, has_tool_success)
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from free_router.core.telemetry import (
    EstimateState,
    Observation,
    ObservedEstimate,
    Outcome,
    decay,
)


def _obs(
    provider: str = "google",
    model_id: str = "m1",
    outcome: Outcome = Outcome.SUCCESS,
    latency_ms: float = 100.0,
    ttfb_ms: float | None = None,
    tool_requested: bool = False,
    tool_valid: bool | None = None,
    reserved_tokens: int | None = None,
    actual_tokens: int | None = None,
    recorded_at: datetime | None = None,
) -> Observation:
    return Observation(
        provider=provider,
        model_id=model_id,
        outcome=outcome,
        latency_ms=latency_ms,
        ttfb_ms=ttfb_ms,
        tool_requested=tool_requested,
        tool_valid=tool_valid,
        reserved_tokens=reserved_tokens,
        actual_tokens=actual_tokens,
        recorded_at=recorded_at or datetime.now(UTC),
    )


class TestDecayFormula:
    def test_zero_elapsed_keeps_previous(self) -> None:
        # alpha = 1.0 - 0.5 ** 0 = 0
        # ewma = 0 * observation + 1 * previous = previous
        assert decay(previous=100.0, observation=200.0, elapsed=0.0, half_life=60.0) == 100.0

    def test_negative_elapsed_clamped_to_zero(self) -> None:
        assert decay(previous=100.0, observation=200.0, elapsed=-5.0, half_life=60.0) == 100.0

    def test_at_half_life(self) -> None:
        # alpha = 1.0 - 0.5 ** 1 = 0.5
        # ewma = 0.5 * 200 + 0.5 * 100 = 150
        res = decay(previous=100.0, observation=200.0, elapsed=60.0, half_life=60.0)
        assert abs(res - 150.0) < 1e-10

    def test_large_elapsed_approaches_observation(self) -> None:
        # After 10 half-lives, weight on observation is ~99.9%
        res = decay(previous=100.0, observation=200.0, elapsed=600.0, half_life=60.0)
        assert abs(res - 200.0) < 0.2


class TestEstimateStateUpdate:
    def test_first_observation_initializes_metrics(self) -> None:
        state = EstimateState()
        obs = _obs(
            latency_ms=150.0,
            ttfb_ms=50.0,
            outcome=Outcome.SUCCESS,
            tool_valid=True,
            reserved_tokens=100,
            actual_tokens=90,
        )
        state.update(obs, half_life_seconds=3600.0)

        assert state.latency_ms == 150.0
        assert state.ttfb_ms == 50.0
        assert state.success_rate == 1.0
        assert state.tool_success_rate == 1.0
        assert state.quota_error_ratio == (10.0 / 90.0)
        assert state.latency_samples == 1
        assert state.outcome_samples == 1
        assert state.tool_samples == 1
        assert state.quota_samples == 1

    def test_provider_error_updates_success_rate_to_zero(self) -> None:
        state = EstimateState()
        obs = _obs(outcome=Outcome.PROVIDER_ERROR)
        state.update(obs, half_life_seconds=3600.0)

        assert state.success_rate == 0.0
        assert state.outcome_samples == 1
        assert state.latency_samples == 0  # Provider error doesn't score latency

    def test_rate_limited_does_not_affect_reliability(self) -> None:
        state = EstimateState()
        obs = _obs(outcome=Outcome.RATE_LIMITED)
        state.update(obs, half_life_seconds=3600.0)

        assert state.success_rate is None
        assert state.outcome_samples == 0
        assert state.latency_samples == 0

    def test_subsequent_decay(self) -> None:
        state = EstimateState()
        t0 = datetime.now(UTC)
        state.update(_obs(latency_ms=100.0, recorded_at=t0), half_life_seconds=60.0)
        # 60s later: new observation is 200ms -> should decay to 150ms
        t1 = t0 + timedelta(seconds=60)
        state.update(_obs(latency_ms=200.0, recorded_at=t1), half_life_seconds=60.0)

        assert abs((state.latency_ms or 0) - 150.0) < 1e-10
        assert state.latency_samples == 2


class TestObservedEstimateProperties:
    def test_min_samples_threshold(self) -> None:
        est = ObservedEstimate(
            latency_ms=100.0,
            success_rate=1.0,
            tool_success_rate=1.0,
            latency_samples=4,
            outcome_samples=5,
            tool_samples=5,
            min_samples=5,
        )
        assert not est.has_latency  # 4 < 5
        assert est.has_reliability  # 5 >= 5
        assert est.has_tool_success  # 5 >= 5
