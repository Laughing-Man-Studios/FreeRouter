"""Offline replay harness for adaptive telemetry policy evaluation (M5, ADR-0013).

Replays metadata-only ``Observation`` records through the same EWMA state
machine used by ``TelemetryRecorder`` without contacting any provider or
modifying the database.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from free_router.core.config import RoutingWeights
from free_router.core.telemetry import EstimateState, Observation, Outcome

__all__ = [
    "ChangedSelection",
    "DEFAULT_RECOVERY_SUCCESS_THRESHOLD",
    "DemotionPeriod",
    "ModelQuotaErrorSummary",
    "ModelRecoverySummary",
    "ModelToolValiditySummary",
    "QuotaErrorSummary",
    "REPLAY_LIMITATION",
    "ReplayDatabaseError",
    "ReplayModelEstimate",
    "ReplayReport",
    "ReplaySettings",
    "ToolValiditySummary",
    "load_observations_from_db",
    "main",
    "replay",
]

DEFAULT_DB_PATH = Path("data/router.db")
DEFAULT_RECOVERY_SUCCESS_THRESHOLD = 0.90

REPLAY_LIMITATION = (
    "Replay can evaluate candidate estimator settings (half_life_seconds, min_samples, "
    "reliability_floor) and routing weights using stored normalized components, but it "
    "cannot evaluate a different latency prior or a different scoring or EWMA formula "
    "because those inputs are already baked into the stored decision snapshots. The "
    "candidate set is fixed at record time: models excluded then by capability, cooling "
    "or exhausted quota were never stored and cannot win in replay. Components are the "
    "values recorded at decision time, rounded to three decimal places, so near-ties may "
    "rank differently from the live router."
)

_RELIABILITY_FAILURE_OUTCOMES = frozenset(
    {
        Outcome.PROVIDER_ERROR,
        Outcome.TIMEOUT,
        Outcome.TRANSPORT_ERROR,
        Outcome.INVALID_RESPONSE,
    }
)
_NON_RELIABILITY_OUTCOMES = frozenset(
    {
        Outcome.RATE_LIMITED,
        Outcome.REQUEST_ERROR,
        Outcome.CLIENT_ABORTED,
    }
)


class ReplayDatabaseError(Exception):
    """Raised when the replay SQLite database is missing, unreadable, or empty."""


class ReplaySettings(BaseModel):
    """Estimator and scoring settings evaluated by ``replay()``.

    ``weights=None`` means each stored decision snapshot is ranked under the weights
    it recorded when it was made. An explicit value overrides every snapshot and is
    reported as an override, so a policy change inside the corpus cannot be mistaken
    for an estimator effect.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    half_life_seconds: float = Field(default=3600.0, gt=0)
    min_samples: int = Field(default=5, ge=1)
    reliability_floor: float = Field(default=0.5, ge=0, le=1)
    weights: RoutingWeights | None = Field(default=None)
    recovery_success_threshold: float = Field(
        default=DEFAULT_RECOVERY_SUCCESS_THRESHOLD, gt=0, le=1
    )


class ReplayModelEstimate(BaseModel):
    """Final EWMA estimates and multiplier range for one ``(provider, model_id)``.

    ``min_multiplier`` and ``max_multiplier`` span every multiplier replay used to
    rank a candidate or computed after an observation, so they cover the values the
    report's decisions actually depended on.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    model_id: str
    latency_ms: float | None
    ttfb_ms: float | None
    success_rate: float | None
    tool_success_rate: float | None
    quota_error_ratio: float | None
    latency_samples: int
    outcome_samples: int
    tool_samples: int
    quota_samples: int
    final_multiplier: float
    min_multiplier: float
    max_multiplier: float
    outcome_counts: dict[str, int]


class ChangedSelection(BaseModel):
    """One ``free`` decision where replay chose a different model than recorded."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    recorded_at: datetime
    original_selected: str
    replayed_selected: str
    neutral_winner: str
    replayed_score: float
    original_candidate_score: float | None
    candidate_multipliers: dict[str, float]


class DemotionPeriod(BaseModel):
    """Continuous span where a neutral-winner model lost ``#1`` due to multiplier < 1.0."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str
    start: datetime
    end: datetime
    duration_seconds: float
    decision_count: int
    ongoing: bool


class ModelRecoverySummary(BaseModel):
    """Post-burst recovery summary for one model.

    ``recovery_time_seconds`` is the canonical, rank-based measure: the time from
    the end of the model's last failure burst to the first later snapshot where it
    regained neutral first place. ``ewma_recovery_seconds`` is the supplementary
    measure of when its EWMA success rate crossed ``recovery_success_threshold``.

    ``recovery_status`` distinguishes the three outcomes so ``recovered`` is never
    read as agreeing to something that did not happen:

    - ``never_demoted``: the model did not lose first place after its last burst.
    - ``recovered``: it was demoted and regained first place within the window.
    - ``not_recovered``: it was demoted and had not regained first place by the end.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str
    last_burst_end: datetime | None
    demoted_after_burst: bool
    recovery_status: Literal["never_demoted", "recovered", "not_recovered"]
    recovery_time_seconds: float | None
    recovered: bool
    ewma_recovery_seconds: float | None
    ewma_recovered: bool | None


class ModelQuotaErrorSummary(BaseModel):
    """Quota prediction accuracy summary for one model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    samples: int
    final_ewma_error_ratio: float | None
    mean_error_ratio: float | None
    max_error_ratio: float | None
    total_reserved_tokens: int
    total_actual_tokens: int


class QuotaErrorSummary(BaseModel):
    """Aggregate quota prediction accuracy across all replayed observations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    samples: int
    mean_error_ratio: float | None
    max_error_ratio: float | None
    total_reserved_tokens: int
    total_actual_tokens: int
    per_model: dict[str, ModelQuotaErrorSummary]


class ModelToolValiditySummary(BaseModel):
    """Tool-call structural validity summary for one model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_requested_count: int
    tool_valid_count: int
    tool_invalid_count: int
    final_ewma_success_rate: float | None
    observed_validity_rate: float | None


class ToolValiditySummary(BaseModel):
    """Aggregate tool-call structural validity across all replayed observations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_requested_count: int
    tool_valid_count: int
    tool_invalid_count: int
    overall_validity_rate: float | None
    per_model: dict[str, ModelToolValiditySummary]


class ReplayReport(BaseModel):
    """Complete offline replay report (T104, ADR-0013)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    settings: ReplaySettings
    observation_count: int
    free_decision_count: int
    skipped_malformed_rows: int = 0
    skipped_decision_rows: int = 0
    weights_source: Literal["stored", "override"]
    snapshots_without_stored_weights: int = 0
    unresolved_candidates: list[str] = Field(default_factory=list)
    window_start: datetime | None
    window_end: datetime | None
    models: dict[str, ReplayModelEstimate]
    changed_selection_count: int
    changed_selections: list[ChangedSelection]
    longest_demotion: DemotionPeriod | None
    longest_demotion_by_model: dict[str, DemotionPeriod]
    recovery_by_model: dict[str, ModelRecoverySummary]
    quota_error_summary: QuotaErrorSummary
    tool_validity_summary: ToolValiditySummary
    limitation: str = REPLAY_LIMITATION


@dataclass(slots=True)
class _ActiveDemotion:
    model: str
    start: datetime
    decision_count: int = 1


@dataclass(slots=True)
class _ModelTracker:
    min_multiplier: float = 1.0
    max_multiplier: float = 1.0
    outcome_counts: dict[str, int] | None = None
    # Burst & recovery state
    last_burst_end: datetime | None = None
    demoted_in_or_after_burst: bool = False
    rank_recovered_at: datetime | None = None
    ewma_dropped_below_threshold: bool = False
    ewma_recovered_at: datetime | None = None
    # Quota & tool counters
    quota_errors: list[float] | None = None
    total_reserved: int = 0
    total_actual: int = 0
    tool_requested: int = 0
    tool_valid: int = 0
    tool_invalid: int = 0


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _effective_multiplier(
    state: EstimateState | None,
    *,
    min_samples: int,
    reliability_floor: float,
) -> float:
    if state is None:
        return 1.0
    est = state.to_observed_estimate(min_samples)
    if not est.has_reliability or est.success_rate is None:
        return 1.0
    reliability = max(0.0, min(1.0, est.success_rate))
    return max(0.0, min(1.0, reliability_floor + (1.0 - reliability_floor) * reliability))


def _ext_name(key: tuple[str, str]) -> str:
    provider, model_id = key
    return f"{provider}/{model_id}" if provider else model_id


class _ModelResolver:
    """Map a decision snapshot's candidate name to an observed ``(provider, model_id)``.

    Candidate names are configuration model ids (``google/gemini-3.5-flash-lite``),
    while observations carry the provider and provider-side model id separately. The
    two only coincide when an id is literally ``provider/model_id``. A split on ``/``
    is therefore a fallback, not the rule: resolving by string alone silently gives a
    real model the neutral multiplier of an unobserved one, which understates
    demotions. This resolver prefers exact matches built from the observations and
    records anything it cannot place so the report can say so.
    """

    def __init__(self) -> None:
        self._by_name: dict[str, tuple[str, str]] = {}
        self._keys: set[tuple[str, str]] = set()
        self._by_model_id: dict[str, set[tuple[str, str]]] = {}
        self.unresolved: set[str] = set()

    def register(self, provider: str, model_id: str) -> None:
        key = (provider, model_id)
        self._keys.add(key)
        self._by_name.setdefault(_ext_name(key), key)
        self._by_model_id.setdefault(model_id, set()).add(key)

    def register_alias(self, name: str, key: tuple[str, str]) -> None:
        self._by_name.setdefault(name, key)

    def resolve(self, name: str) -> tuple[str, str] | None:
        direct = self._by_name.get(name)
        if direct is not None:
            return direct

        if "/" in name:
            provider, model_id = name.split("/", 1)
            split_key = (provider, model_id)
            if split_key in self._keys:
                return split_key
            suffix = self._by_model_id.get(model_id)
            if suffix is not None and len(suffix) == 1:
                return next(iter(suffix))

        same_id = self._by_model_id.get(name)
        if same_id is not None and len(same_id) == 1:
            return next(iter(same_id))

        self.unresolved.add(name)
        return None


def _parse_snapshot_weights(raw: Any) -> RoutingWeights | None:
    """Rebuild a snapshot's recorded weights, or ``None`` when absent or invalid."""
    if not isinstance(raw, dict):
        return None
    try:
        return RoutingWeights(**raw)
    except (ValueError, TypeError):
        return None


def _compute_base_score(components: dict[str, Any], weights: RoutingWeights) -> float:
    w_total = weights.quality + weights.tool_support + weights.latency
    q = float(components.get("quality", 0.0))
    t = float(components.get("tool_support", 0.0))
    lat = float(components.get("latency", 0.0))
    return (weights.quality * q + weights.tool_support * t + weights.latency * lat) / w_total


def _resolve_settings(
    settings: ReplaySettings | None,
    *,
    half_life_seconds: float | None,
    min_samples: int | None,
    reliability_floor: float | None,
    weights: RoutingWeights | None,
) -> ReplaySettings:
    base = settings or ReplaySettings()
    updates: dict[str, Any] = {}
    if half_life_seconds is not None:
        updates["half_life_seconds"] = half_life_seconds
    if min_samples is not None:
        updates["min_samples"] = min_samples
    if reliability_floor is not None:
        updates["reliability_floor"] = reliability_floor
    if weights is not None:
        updates["weights"] = weights
    return base.model_copy(update=updates) if updates else base


def replay(
    observations: Iterable[Observation],
    settings: ReplaySettings | None = None,
    *,
    half_life_seconds: float | None = None,
    min_samples: int | None = None,
    reliability_floor: float | None = None,
    weights: RoutingWeights | None = None,
    skipped_malformed_rows: int = 0,
    skipped_decision_rows: int = 0,
) -> ReplayReport:
    """Replay ``observations`` through the EWMA estimator and candidate ranker.

    With no ``weights`` override, each snapshot is ranked under the weights recorded
    with it, so a policy change inside the corpus is not reported as an estimator
    effect. Ties between equal scores resolve to the candidate's position in the
    stored snapshot, which is the recorded rank order rather than the router's config
    declaration order; a selection change caused only by such a tie is an artefact of
    the recording, not a policy effect.
    """
    cfg = _resolve_settings(
        settings,
        half_life_seconds=half_life_seconds,
        min_samples=min_samples,
        reliability_floor=reliability_floor,
        weights=weights,
    )
    ordered = sorted(observations, key=lambda o: _ensure_utc(o.recorded_at))

    states: dict[tuple[str, str], EstimateState] = {}
    trackers: dict[tuple[str, str], _ModelTracker] = {}

    # Resolve every model name up front, so a candidate seen only in a snapshot (for
    # example a model that has not answered yet) is still matched to its observations
    # later in the window without depending on iteration order.
    resolver = _ModelResolver()
    for obs in ordered:
        resolver.register(obs.provider, obs.model_id)

    changed_selections: list[ChangedSelection] = []
    active_demotions: dict[str, _ActiveDemotion] = {}
    completed_demotions: list[DemotionPeriod] = []
    free_decision_count = 0
    snapshots_without_stored_weights = 0

    for obs in ordered:
        obs_ts = _ensure_utc(obs.recorded_at)
        obs_key = (obs.provider, obs.model_id)

        # 1. Evaluate stored free decision against pre-observation state.
        if obs.decision is not None:
            free_decision_count += 1
            selected_orig = str(obs.decision["selected"])
            resolver.register_alias(selected_orig, obs_key)

            snapshot_weights = cfg.weights
            if snapshot_weights is None:
                snapshot_weights = _parse_snapshot_weights(obs.decision.get("weights"))
                if snapshot_weights is None:
                    snapshots_without_stored_weights += 1
                    snapshot_weights = RoutingWeights()

            raw_candidates: list[dict[str, Any]] = obs.decision["candidates"]
            neutral_scored: list[tuple[int, str, float]] = []
            actual_scored: list[tuple[int, str, float, float]] = []
            candidate_multipliers: dict[str, float] = {}
            candidate_keys: dict[str, tuple[str, str] | None] = {}

            for idx, cand in enumerate(raw_candidates):
                cand_model = str(cand["model"])
                cand_key = resolver.resolve(cand_model)
                candidate_keys[cand_model] = cand_key
                cand_state = states.get(cand_key) if cand_key is not None else None
                mult = _effective_multiplier(
                    cand_state,
                    min_samples=cfg.min_samples,
                    reliability_floor=cfg.reliability_floor,
                )
                if cand_key is not None and cand_state is not None:
                    cand_tracker = trackers.setdefault(cand_key, _ModelTracker())
                    cand_tracker.min_multiplier = min(cand_tracker.min_multiplier, mult)
                    cand_tracker.max_multiplier = max(cand_tracker.max_multiplier, mult)
                base_score = _compute_base_score(cand["components"], snapshot_weights)
                final_score = (
                    base_score
                    if mult == 1.0 and 0.0 <= base_score <= 1.0
                    else max(0.0, min(1.0, base_score * mult))
                )
                neutral_scored.append((idx, cand_model, base_score))
                actual_scored.append((idx, cand_model, final_score, mult))
                candidate_multipliers[cand_model] = round(mult, 6)

            neutral_ranked = sorted(neutral_scored, key=lambda x: (-x[2], x[0]))
            actual_ranked = sorted(actual_scored, key=lambda x: (-x[2], x[0]))
            neutral_winner = neutral_ranked[0][1]
            actual_winner = actual_ranked[0][1]
            actual_winner_score = actual_ranked[0][2]

            if actual_winner != selected_orig:
                orig_score = next(
                    (item[2] for item in actual_scored if item[1] == selected_orig),
                    None,
                )
                changed_selections.append(
                    ChangedSelection(
                        recorded_at=obs_ts,
                        original_selected=selected_orig,
                        replayed_selected=actual_winner,
                        neutral_winner=neutral_winner,
                        replayed_score=round(actual_winner_score, 6),
                        original_candidate_score=(
                            round(orig_score, 6) if orig_score is not None else None
                        ),
                        candidate_multipliers=candidate_multipliers,
                    )
                )

            # Neutral-winner counterfactual demotion tracking. Spans are keyed by the
            # canonical provider/model name so every per-model map uses one key form.
            neutral_key = candidate_keys.get(neutral_winner)
            neutral_name = _ext_name(neutral_key) if neutral_key is not None else neutral_winner
            neutral_mult = candidate_multipliers.get(neutral_winner, 1.0)
            is_demoted_now = actual_winner != neutral_winner and neutral_mult < 1.0

            for dem_model in list(active_demotions):
                if not (is_demoted_now and dem_model == neutral_name):
                    span = active_demotions.pop(dem_model)
                    completed_demotions.append(
                        DemotionPeriod(
                            model=span.model,
                            start=span.start,
                            end=obs_ts,
                            duration_seconds=(obs_ts - span.start).total_seconds(),
                            decision_count=span.decision_count,
                            ongoing=False,
                        )
                    )

            if is_demoted_now:
                if neutral_name in active_demotions:
                    active_demotions[neutral_name].decision_count += 1
                else:
                    active_demotions[neutral_name] = _ActiveDemotion(
                        model=neutral_name,
                        start=obs_ts,
                    )
                if neutral_key is not None:
                    nw_tracker = trackers.setdefault(neutral_key, _ModelTracker())
                    if nw_tracker.last_burst_end is not None:
                        nw_tracker.demoted_in_or_after_burst = True
                        nw_tracker.rank_recovered_at = None
            else:
                actual_key = candidate_keys.get(actual_winner)
                aw_tracker = trackers.get(actual_key) if actual_key is not None else None
                if (
                    aw_tracker is not None
                    and aw_tracker.last_burst_end is not None
                    and aw_tracker.demoted_in_or_after_burst
                    and aw_tracker.rank_recovered_at is None
                    and actual_winner == neutral_winner
                    and obs_ts > aw_tracker.last_burst_end
                ):
                    aw_tracker.rank_recovered_at = obs_ts

        # 2. Update EWMA state and per-model diagnostic trackers.
        state = states.setdefault(obs_key, EstimateState())
        state.update(obs, cfg.half_life_seconds)

        tracker = trackers.setdefault(obs_key, _ModelTracker())
        if tracker.outcome_counts is None:
            tracker.outcome_counts = {}
        tracker.outcome_counts[obs.outcome.value] = (
            tracker.outcome_counts.get(obs.outcome.value, 0) + 1
        )

        mult_after = _effective_multiplier(
            state,
            min_samples=cfg.min_samples,
            reliability_floor=cfg.reliability_floor,
        )
        tracker.min_multiplier = min(tracker.min_multiplier, mult_after)
        tracker.max_multiplier = max(tracker.max_multiplier, mult_after)

        # Burst & EWMA recovery tracking
        if obs.outcome in _RELIABILITY_FAILURE_OUTCOMES:
            tracker.last_burst_end = obs_ts
            tracker.rank_recovered_at = None
            tracker.ewma_recovered_at = None
            if (
                state.success_rate is not None
                and state.success_rate < cfg.recovery_success_threshold
            ):
                tracker.ewma_dropped_below_threshold = True
        elif obs.outcome == Outcome.SUCCESS and tracker.last_burst_end is not None:
            if (
                tracker.ewma_dropped_below_threshold
                and tracker.ewma_recovered_at is None
                and state.success_rate is not None
                and state.success_rate >= cfg.recovery_success_threshold
            ):
                tracker.ewma_recovered_at = obs_ts
        elif obs.outcome in _NON_RELIABILITY_OUTCOMES:
            # 429, request_error, client_aborted neither break nor extend a burst.
            pass

        # Tool validity & quota error tracking
        if obs.tool_requested:
            tracker.tool_requested += 1
        if obs.tool_valid is True:
            tracker.tool_valid += 1
        elif obs.tool_valid is False:
            tracker.tool_invalid += 1

        if obs.actual_tokens is not None and obs.reserved_tokens is not None:
            err = abs(obs.actual_tokens - obs.reserved_tokens) / max(obs.actual_tokens, 1)
            if tracker.quota_errors is None:
                tracker.quota_errors = []
            tracker.quota_errors.append(err)
            tracker.total_reserved += obs.reserved_tokens
            tracker.total_actual += obs.actual_tokens

    window_start = _ensure_utc(ordered[0].recorded_at) if ordered else None
    window_end = _ensure_utc(ordered[-1].recorded_at) if ordered else None

    if window_end is not None:
        for span in active_demotions.values():
            completed_demotions.append(
                DemotionPeriod(
                    model=span.model,
                    start=span.start,
                    end=window_end,
                    duration_seconds=(window_end - span.start).total_seconds(),
                    decision_count=span.decision_count,
                    ongoing=True,
                )
            )

    longest_by_model: dict[str, DemotionPeriod] = {}
    for period in completed_demotions:
        prev = longest_by_model.get(period.model)
        if prev is None or (period.duration_seconds, period.decision_count) > (
            prev.duration_seconds,
            prev.decision_count,
        ):
            longest_by_model[period.model] = period

    longest_overall = (
        max(
            completed_demotions,
            key=lambda p: (p.duration_seconds, p.decision_count),
        )
        if completed_demotions
        else None
    )

    models_out: dict[str, ReplayModelEstimate] = {}
    recovery_out: dict[str, ModelRecoverySummary] = {}
    quota_per_model: dict[str, ModelQuotaErrorSummary] = {}
    tool_per_model: dict[str, ModelToolValiditySummary] = {}

    all_errors: list[float] = []
    total_reserved_all = 0
    total_actual_all = 0
    total_tool_req = 0
    total_tool_valid = 0
    total_tool_invalid = 0

    for key in sorted(states):
        provider, model_id = key
        ext_name = _ext_name(key)
        st = states[key]
        tr = trackers[key]
        final_mult = _effective_multiplier(
            st,
            min_samples=cfg.min_samples,
            reliability_floor=cfg.reliability_floor,
        )
        models_out[ext_name] = ReplayModelEstimate(
            provider=provider,
            model_id=model_id,
            latency_ms=st.latency_ms,
            ttfb_ms=st.ttfb_ms,
            success_rate=st.success_rate,
            tool_success_rate=st.tool_success_rate,
            quota_error_ratio=st.quota_error_ratio,
            latency_samples=st.latency_samples,
            outcome_samples=st.outcome_samples,
            tool_samples=st.tool_samples,
            quota_samples=st.quota_samples,
            final_multiplier=round(final_mult, 6),
            min_multiplier=round(tr.min_multiplier, 6),
            max_multiplier=round(tr.max_multiplier, 6),
            outcome_counts=dict(tr.outcome_counts or {}),
        )

        # Recovery summary
        if tr.last_burst_end is None:
            rank_rec_sec = None
            recovered = True
            recovery_status: Literal["never_demoted", "recovered", "not_recovered"] = (
                "never_demoted"
            )
            ewma_rec_sec = None
            ewma_rec: bool | None = None
        else:
            if tr.demoted_in_or_after_burst:
                if tr.rank_recovered_at is not None:
                    rank_rec_sec = (tr.rank_recovered_at - tr.last_burst_end).total_seconds()
                    recovered = True
                    recovery_status = "recovered"
                else:
                    rank_rec_sec = None
                    recovered = False
                    recovery_status = "not_recovered"
            else:
                rank_rec_sec = None
                recovered = True
                recovery_status = "never_demoted"

            if tr.ewma_dropped_below_threshold:
                if tr.ewma_recovered_at is not None:
                    ewma_rec_sec = (tr.ewma_recovered_at - tr.last_burst_end).total_seconds()
                    ewma_rec = True
                else:
                    ewma_rec_sec = None
                    ewma_rec = False
            else:
                ewma_rec_sec = None
                ewma_rec = None

        recovery_out[ext_name] = ModelRecoverySummary(
            model=ext_name,
            last_burst_end=tr.last_burst_end,
            demoted_after_burst=tr.demoted_in_or_after_burst,
            recovery_status=recovery_status,
            recovery_time_seconds=rank_rec_sec,
            recovered=recovered,
            ewma_recovery_seconds=ewma_rec_sec,
            ewma_recovered=ewma_rec,
        )

        # Quota summary
        q_errs = tr.quota_errors or []
        all_errors.extend(q_errs)
        total_reserved_all += tr.total_reserved
        total_actual_all += tr.total_actual
        quota_per_model[ext_name] = ModelQuotaErrorSummary(
            samples=len(q_errs),
            final_ewma_error_ratio=st.quota_error_ratio,
            mean_error_ratio=(sum(q_errs) / len(q_errs)) if q_errs else None,
            max_error_ratio=max(q_errs) if q_errs else None,
            total_reserved_tokens=tr.total_reserved,
            total_actual_tokens=tr.total_actual,
        )

        # Tool validity summary
        total_tool_req += tr.tool_requested
        total_tool_valid += tr.tool_valid
        total_tool_invalid += tr.tool_invalid
        tool_denom = tr.tool_valid + tr.tool_invalid
        tool_per_model[ext_name] = ModelToolValiditySummary(
            tool_requested_count=tr.tool_requested,
            tool_valid_count=tr.tool_valid,
            tool_invalid_count=tr.tool_invalid,
            final_ewma_success_rate=st.tool_success_rate,
            observed_validity_rate=(tr.tool_valid / tool_denom) if tool_denom > 0 else None,
        )

    all_tool_denom = total_tool_valid + total_tool_invalid
    return ReplayReport(
        settings=cfg,
        observation_count=len(ordered),
        free_decision_count=free_decision_count,
        skipped_malformed_rows=skipped_malformed_rows,
        skipped_decision_rows=skipped_decision_rows,
        weights_source="override" if cfg.weights is not None else "stored",
        snapshots_without_stored_weights=snapshots_without_stored_weights,
        unresolved_candidates=sorted(resolver.unresolved),
        window_start=window_start,
        window_end=window_end,
        models=models_out,
        changed_selection_count=len(changed_selections),
        changed_selections=changed_selections,
        longest_demotion=longest_overall,
        longest_demotion_by_model=longest_by_model,
        recovery_by_model=recovery_out,
        quota_error_summary=QuotaErrorSummary(
            samples=len(all_errors),
            mean_error_ratio=(sum(all_errors) / len(all_errors)) if all_errors else None,
            max_error_ratio=max(all_errors) if all_errors else None,
            total_reserved_tokens=total_reserved_all,
            total_actual_tokens=total_actual_all,
            per_model=quota_per_model,
        ),
        tool_validity_summary=ToolValiditySummary(
            tool_requested_count=total_tool_req,
            tool_valid_count=total_tool_valid,
            tool_invalid_count=total_tool_invalid,
            overall_validity_rate=(
                (total_tool_valid / all_tool_denom) if all_tool_denom > 0 else None
            ),
            per_model=tool_per_model,
        ),
    )


def _parse_decision(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    parsed: Any = json.loads(raw) if isinstance(raw, str) else raw
    if parsed is None:
        return None
    if not isinstance(parsed, dict):
        raise ValueError("decision must be a JSON object or null")
    if "selected" not in parsed or not isinstance(parsed["selected"], str):
        raise ValueError("decision missing string 'selected'")
    candidates = parsed.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("decision missing non-empty 'candidates' list")
    for cand in candidates:
        if not isinstance(cand, dict) or not isinstance(cand.get("model"), str):
            raise ValueError("candidate missing string 'model'")
        comps = cand.get("components")
        if not isinstance(comps, dict):
            raise ValueError("candidate missing 'components' dict")
        for dim in ("quality", "tool_support", "latency"):
            if dim not in comps:
                raise ValueError(f"candidate components missing '{dim}'")
            val = comps[dim]
            if (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not math.isfinite(float(val))
            ):
                raise ValueError(f"component '{dim}' must be a finite number")
    return parsed


def _parse_observation_row(row: sqlite3.Row) -> Observation:
    provider = row["provider"]
    model_id = row["model_id"]
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("missing provider")
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("missing model_id")

    outcome = Outcome(str(row["outcome"]))
    raw_ts = row["created_at"]
    if not isinstance(raw_ts, str):
        raise ValueError("missing created_at")
    recorded_at = _ensure_utc(datetime.fromisoformat(raw_ts.replace("Z", "+00:00")))

    def _opt_float(val: Any) -> float | None:
        if val is None:
            return None
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError("expected float")
        if not math.isfinite(float(val)):
            raise ValueError("expected finite float")
        return float(val)

    def _opt_int(val: Any) -> int | None:
        if val is None:
            return None
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError("expected int")
        return val

    def _opt_bool(val: Any) -> bool | None:
        if val is None:
            return None
        if isinstance(val, bool):
            return val
        if isinstance(val, int) and val in (0, 1):
            return bool(val)
        raise ValueError("expected bool")

    return Observation(
        provider=provider,
        model_id=model_id,
        outcome=outcome,
        recorded_at=recorded_at,
        latency_ms=_opt_float(row["latency_ms"]),
        ttfb_ms=_opt_float(row["ttfb_ms"]),
        http_status=_opt_int(row["http_status"]),
        tool_requested=bool(row["tool_requested"]),
        tool_valid=_opt_bool(row["tool_valid"]),
        structured_requested=bool(row["structured_requested"]),
        structured_valid=_opt_bool(row["structured_valid"]),
        reserved_tokens=_opt_int(row["reserved_tokens"]),
        actual_tokens=_opt_int(row["actual_tokens"]),
        decision=_parse_decision(row["decision"]),
    )


def load_observations_from_db(db_path: Path) -> tuple[list[Observation], int, int]:
    """Load observations from ``db_path`` strictly read-only, skipping malformed rows.

    Returns ``(observations, skipped_rows, skipped_decision_rows)``. A row that
    carried a decision snapshot but failed to parse is counted separately: if every
    decision-bearing row is malformed, replay raises rather than reporting a
    healthy-looking empty decision set.
    """
    if not db_path.exists() or not db_path.is_file():
        raise ReplayDatabaseError(f"Replay database not found: {db_path}")

    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise ReplayDatabaseError(f"Cannot open replay database '{db_path}': {exc}") from exc

    try:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            "SELECT created_at, provider, model_id, outcome, http_status, "
            "latency_ms, ttfb_ms, tool_requested, tool_valid, "
            "structured_requested, structured_valid, reserved_tokens, "
            "actual_tokens, decision "
            "FROM telemetry_observations "
            "ORDER BY created_at ASC, id ASC"
        )
        rows = cursor.fetchall()
    except sqlite3.Error as exc:
        raise ReplayDatabaseError(
            f"Replay database '{db_path}' is missing or has an incompatible "
            f"telemetry_observations table: {exc}"
        ) from exc
    finally:
        conn.close()

    if not rows:
        raise ReplayDatabaseError(f"Replay database '{db_path}' contains no observations.")

    observations: list[Observation] = []
    skipped = 0
    skipped_decision_rows = 0
    valid_decisions = 0
    for row in rows:
        try:
            parsed = _parse_observation_row(row)
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            skipped += 1
            raw_decision = row["decision"]
            if raw_decision is not None and not (
                isinstance(raw_decision, str) and raw_decision.strip() in {"", "null"}
            ):
                skipped_decision_rows += 1
            continue
        observations.append(parsed)
        if parsed.decision is not None:
            valid_decisions += 1

    if not observations:
        raise ReplayDatabaseError(
            f"Replay database '{db_path}' contains no valid observations "
            f"({skipped} malformed rows skipped)."
        )
    if valid_decisions == 0 and skipped_decision_rows > 0:
        raise ReplayDatabaseError(
            f"Replay database '{db_path}' has {skipped_decision_rows} malformed "
            f"decision snapshot row(s) and no valid one; refusing to report an empty "
            f"decision set as a clean result."
        )
    return observations, skipped, skipped_decision_rows


def _parse_weights(raw: str) -> RoutingWeights:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ValueError("weights string cannot be empty")
    parsed: dict[str, float] = {}
    for part in parts:
        if "=" not in part:
            raise ValueError(f"invalid weight entry '{part}'; expected key=value")
        k, v = part.split("=", 1)
        parsed[k.strip()] = float(v.strip())
    return RoutingWeights(**parsed)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m free_router.telemetry.replay",
        description="Offline replay harness for adaptive telemetry policy evaluation.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="Path to SQLite database (opened read-only). Default: data/router.db",
    )
    parser.add_argument(
        "--half-life",
        type=float,
        default=3600.0,
        help="EWMA half-life in seconds (> 0). Default: 3600.0",
    )
    parser.add_argument(
        "--min-samples",
        type=int,
        default=5,
        help="Minimum samples before an estimate is applied (>= 1). Default: 5",
    )
    parser.add_argument(
        "--floor",
        type=float,
        default=0.5,
        help="Reliability multiplier floor in [0, 1]. Default: 0.5",
    )
    parser.add_argument(
        "--weights",
        type=str,
        default=None,
        help=(
            "Override routing weights, e.g. quality=0.6,tool_support=0.3,latency=0.1. "
            "Omit to rank each snapshot under the weights it recorded."
        ),
    )
    parser.add_argument(
        "--recovery-threshold",
        type=float,
        default=DEFAULT_RECOVERY_SUCCESS_THRESHOLD,
        help="Supplementary EWMA success_rate recovery threshold in (0, 1]. Default: 0.90",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``python -m free_router.telemetry.replay``."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        weights = _parse_weights(args.weights) if args.weights is not None else None
        settings = ReplaySettings(
            half_life_seconds=args.half_life,
            min_samples=args.min_samples,
            reliability_floor=args.floor,
            weights=weights,
            recovery_success_threshold=args.recovery_threshold,
        )
    except (ValueError, ValidationError) as exc:
        print(f"Invalid replay settings: {exc}", file=sys.stderr)
        return 2

    try:
        observations, skipped, skipped_decisions = load_observations_from_db(args.db)
    except ReplayDatabaseError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    report = replay(
        observations,
        settings,
        skipped_malformed_rows=skipped,
        skipped_decision_rows=skipped_decisions,
    )
    print(report.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
