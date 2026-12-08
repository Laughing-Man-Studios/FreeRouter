"""Tests for the offline replay harness (T104–T106, ADR-0013)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from free_router.core.config import RoutingWeights, TelemetryConfig
from free_router.core.telemetry import Observation, Outcome, TelemetryRecorder
from free_router.migrations import run_migrations
from free_router.telemetry.persistence import TelemetryStore
from free_router.telemetry.replay import (
    REPLAY_LIMITATION,
    ReplayDatabaseError,
    ReplaySettings,
    load_observations_from_db,
    main,
    replay,
)

T0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)


def _decision(
    *,
    selected: str,
    candidates: list[tuple[str, dict[str, float]]],
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    return {
        "weights": weights or {"quality": 0.6, "tool_support": 0.3, "latency": 0.1},
        "candidates": [{"model": m, "components": c} for m, c in candidates],
        "selected": selected,
    }


def _obs(
    *,
    provider: str = "google",
    model_id: str = "model-a",
    offset_s: float = 0.0,
    outcome: Outcome = Outcome.SUCCESS,
    latency_ms: float | None = 500.0,
    ttfb_ms: float | None = None,
    http_status: int | None = 200,
    tool_requested: bool = False,
    tool_valid: bool | None = None,
    reserved_tokens: int | None = None,
    actual_tokens: int | None = None,
    decision: dict[str, Any] | None = None,
) -> Observation:
    return Observation(
        provider=provider,
        model_id=model_id,
        outcome=outcome,
        recorded_at=T0 + timedelta(seconds=offset_s),
        latency_ms=latency_ms,
        ttfb_ms=ttfb_ms,
        http_status=http_status,
        tool_requested=tool_requested,
        tool_valid=tool_valid,
        reserved_tokens=reserved_tokens,
        actual_tokens=actual_tokens,
        decision=decision,
    )


class _NoOpStore:
    async def write_observation(
        self, obs: Observation, aggregate_row: dict[str, Any] | None
    ) -> None:
        return None

    async def record_observation(self, obs: Observation) -> None:
        return None

    async def upsert_aggregate(self, row: dict[str, Any]) -> None:
        return None

    async def load_aggregates(self) -> list[dict[str, Any]]:
        return []

    async def prune_observations(self) -> int:
        return 0


def _deterministic_multi_model_sequence() -> list[Observation]:
    """Deterministic multi-model sequence spanning several half-lives (T106).

    Model A (google/model-a): higher quality prior (0.90), faster prior (0.85).
    Model B (mistral/model-b): lower quality prior (0.70), slower prior (0.60).
    """
    cands = [
        ("google/model-a", {"quality": 0.90, "tool_support": 1.0, "latency": 0.85}),
        ("mistral/model-b", {"quality": 0.70, "tool_support": 1.0, "latency": 0.60}),
    ]
    seq: list[Observation] = []

    # 1. Warmup: 5 successes each (meets min_samples=5).
    for i in range(5):
        seq.append(
            _obs(
                provider="google",
                model_id="model-a",
                offset_s=i * 60.0,
                outcome=Outcome.SUCCESS,
                latency_ms=700.0,
                ttfb_ms=120.0,
                tool_requested=True,
                tool_valid=True,
                reserved_tokens=100,
                actual_tokens=90,
                decision=_decision(selected="google/model-a", candidates=cands),
            )
        )
        seq.append(
            _obs(
                provider="mistral",
                model_id="model-b",
                offset_s=i * 60.0 + 30.0,
                outcome=Outcome.SUCCESS,
                latency_ms=1500.0,
                ttfb_ms=250.0,
                tool_requested=True,
                tool_valid=True,
                reserved_tokens=100,
                actual_tokens=95,
                decision=None,
            )
        )

    # 2. Failure burst on model-a (with a 429 in the middle that must not break the burst).
    # Spaced 15m apart so EWMA with 3600s half-life drops enough to demote model-a.
    burst_specs = [
        (900.0, Outcome.PROVIDER_ERROR, 502, None, None),
        (1200.0, Outcome.RATE_LIMITED, 429, None, None),
        (1800.0, Outcome.TIMEOUT, 504, 5000.0, None),
        (2700.0, Outcome.INVALID_RESPONSE, 200, 400.0, False),
        (3600.0, Outcome.PROVIDER_ERROR, 500, None, None),
        (4500.0, Outcome.TIMEOUT, 504, 5000.0, None),
    ]
    for offset, out, status, lat, t_valid in burst_specs:
        seq.append(
            _obs(
                provider="google",
                model_id="model-a",
                offset_s=offset,
                outcome=out,
                latency_ms=lat,
                http_status=status,
                tool_requested=t_valid is not None,
                tool_valid=t_valid,
                decision=_decision(selected="google/model-a", candidates=cands),
            )
        )

    # 3. Free requests during demotion + recovery tail on model-a across several half-lives.
    for j in range(12):
        t = 5400.0 + j * 1800.0  # every 30m across ~6 hours
        seq.append(
            _obs(
                provider="google",
                model_id="model-a",
                offset_s=t,
                outcome=Outcome.SUCCESS,
                latency_ms=650.0,
                ttfb_ms=110.0,
                tool_requested=True,
                tool_valid=True,
                reserved_tokens=120,
                actual_tokens=100,
                decision=_decision(selected="google/model-a", candidates=cands),
            )
        )

    return seq


def test_replay_matches_recorder_estimates_exactly() -> None:
    """T104: replay() reproduces TelemetryRecorder's EWMA estimates to float tolerance."""
    seq = _deterministic_multi_model_sequence()
    recorder = TelemetryRecorder(_NoOpStore(), TelemetryConfig(half_life_seconds=3600.0))
    for obs in seq:
        recorder.observe(obs)

    report = replay(seq, half_life_seconds=3600.0, min_samples=5, reliability_floor=0.5)

    for ext_id, rep_est in report.models.items():
        rec_est = recorder.estimates_for(rep_est.provider, rep_est.model_id)
        assert rec_est is not None, ext_id
        assert rep_est.latency_ms == pytest.approx(rec_est.latency_ms)
        assert rep_est.ttfb_ms == pytest.approx(rec_est.ttfb_ms)
        assert rep_est.success_rate == pytest.approx(rec_est.success_rate)
        assert rep_est.tool_success_rate == pytest.approx(rec_est.tool_success_rate)
        assert rep_est.quota_error_ratio == pytest.approx(rec_est.quota_error_ratio)
        assert rep_est.latency_samples == rec_est.latency_samples
        assert rep_est.outcome_samples == rec_est.outcome_samples
        assert rep_est.tool_samples == rec_est.tool_samples
        assert rep_est.quota_samples == rec_est.quota_samples


def test_floor_half_life_and_weights_alter_selections_and_recovery() -> None:
    """T104: floor changes selections; half-life changes recovery; weights re-rank."""
    seq = _deterministic_multi_model_sequence()

    rep_default = replay(seq, half_life_seconds=3600.0, min_samples=5, reliability_floor=0.5)
    rep_high_floor = replay(seq, half_life_seconds=3600.0, min_samples=5, reliability_floor=0.95)
    rep_fast_hl = replay(seq, half_life_seconds=600.0, min_samples=5, reliability_floor=0.5)

    assert rep_default.changed_selection_count > 0
    assert rep_default.longest_demotion is not None
    assert rep_default.longest_demotion.model == "google/model-a"
    assert rep_default.longest_demotion.duration_seconds > 0

    # With floor=0.95, model-a retains enough score to never lose #1.
    assert rep_high_floor.changed_selection_count == 0
    assert rep_high_floor.longest_demotion is None
    assert rep_high_floor.recovery_by_model["google/model-a"].demoted_after_burst is False

    # Shorter half-life recovers faster than 3600s.
    rec_default = rep_default.recovery_by_model["google/model-a"]
    rec_fast = rep_fast_hl.recovery_by_model["google/model-a"]
    assert rec_default.recovered is True
    assert rec_fast.recovered is True
    assert rec_default.recovery_time_seconds is not None
    assert rec_fast.recovery_time_seconds is not None
    assert rec_fast.recovery_time_seconds < rec_default.recovery_time_seconds

    # Weights that favour latency over quality still work cleanly.
    rep_lat = replay(
        seq,
        weights=RoutingWeights(quality=0.1, tool_support=0.1, latency=0.8),
    )
    assert rep_lat.settings.weights.latency == 0.8
    assert rep_lat.limitation == REPLAY_LIMITATION


def test_unrecovered_burst_reports_null_and_false() -> None:
    """Unrecovered demotion reports recovery_time_seconds=None and recovered=False."""
    cands = [
        ("google/model-a", {"quality": 0.90, "tool_support": 1.0, "latency": 0.90}),
        ("mistral/model-b", {"quality": 0.70, "tool_support": 1.0, "latency": 0.70}),
    ]
    seq = [
        _obs(offset_s=0.0, outcome=Outcome.PROVIDER_ERROR),
        _obs(offset_s=60.0, outcome=Outcome.PROVIDER_ERROR),
        _obs(
            offset_s=120.0,
            outcome=Outcome.SUCCESS,
            decision=_decision(selected="google/model-a", candidates=cands),
        ),
    ]
    rep = replay(seq, min_samples=2, reliability_floor=0.5)
    rec = rep.recovery_by_model["google/model-a"]
    assert rec.demoted_after_burst is True
    assert rec.recovered is False
    assert rec.recovery_time_seconds is None
    assert rep.longest_demotion is not None
    assert rep.longest_demotion.ongoing is True


def test_rate_limited_does_not_lower_reliability() -> None:
    """429, request_error, and client_aborted do not lower reliability in replay."""
    seq = [
        _obs(offset_s=0.0, outcome=Outcome.SUCCESS),
        _obs(offset_s=10.0, outcome=Outcome.RATE_LIMITED, http_status=429),
        _obs(offset_s=20.0, outcome=Outcome.REQUEST_ERROR, http_status=400),
        _obs(offset_s=30.0, outcome=Outcome.CLIENT_ABORTED, http_status=None),
    ]
    rep = replay(seq, min_samples=1)
    est = rep.models["google/model-a"]
    assert est.outcome_samples == 1
    assert est.success_rate == 1.0
    assert est.final_multiplier == 1.0


@pytest.mark.asyncio
async def test_sqlite_readonly_malformed_rows_and_no_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T105: read-only SQLite, malformed row skipping, explicit 'null', and zero-HTTP guard."""
    db_path = tmp_path / "replay.db"
    run_migrations(db_path)

    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
    store = TelemetryStore(engine)
    cands = [
        ("google/model-a", {"quality": 0.90, "tool_support": 1.0, "latency": 0.90}),
    ]
    await store.record_observation(
        _obs(offset_s=0.0, decision=_decision(selected="google/model-a", candidates=cands))
    )
    # Explicit-model observation stores JSON 'null' in decision column.
    await store.record_observation(_obs(offset_s=10.0, decision=None))
    await engine.dispose()

    # Inject 2 malformed rows directly via sqlite3.
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO telemetry_observations "
        "(created_at, provider, model_id, outcome, tool_requested, structured_requested) "
        "VALUES ('2026-12-07T12:01:00+00:00', 'google', 'model-a', 'not_an_outcome', 0, 0)"
    )
    conn.execute(
        "INSERT INTO telemetry_observations "
        "(created_at, provider, model_id, outcome, tool_requested, structured_requested, decision) "
        "VALUES ('2026-12-07T12:02:00+00:00', 'google', 'model-a', 'success', 0, 0, '{bad_json')"
    )
    conn.commit()
    conn.close()

    # Make DB read-only on disk to prove replay never writes.
    db_path.chmod(0o444)

    # Install failing HTTP transports to prove zero quota spend.
    def _forbid_http(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("HTTP transport must never be called by replay")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid_http)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid_http)

    exit_code = main(["--db", str(db_path), "--half-life", "3600", "--min-samples", "1"])
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["observation_count"] == 2
    assert payload["free_decision_count"] == 1
    assert payload["skipped_malformed_rows"] == 2
    assert payload["skipped_decision_rows"] == 1
    assert payload["limitation"] == REPLAY_LIMITATION


def test_missing_and_empty_db_exit_nonzero_naming_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T105: missing or empty database exits non-zero and names the path."""
    missing = tmp_path / "does_not_exist.db"
    assert main(["--db", str(missing)]) != 0
    assert str(missing) in capsys.readouterr().err

    empty_db = tmp_path / "empty.db"
    run_migrations(empty_db)
    assert main(["--db", str(empty_db)]) != 0
    assert str(empty_db) in capsys.readouterr().err

    with pytest.raises(ReplayDatabaseError, match="empty.db"):
        load_observations_from_db(empty_db)
    assert ReplaySettings().min_samples == 5


def _insert_row(
    conn: sqlite3.Connection,
    *,
    created_at: str,
    provider: str = "google",
    model_id: str = "model-a",
    outcome: str = "success",
    decision: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO telemetry_observations "
        "(created_at, provider, model_id, outcome, tool_requested, "
        "structured_requested, decision) VALUES (?, ?, ?, ?, 0, 0, ?)",
        (created_at, provider, model_id, outcome, decision),
    )


def test_unprefixed_candidate_id_uses_observed_state() -> None:
    """A candidate id that is not ``provider/model`` still resolves to its observations.

    Without resolution the model would keep the neutral multiplier of an unobserved
    one: no demotion would be recorded and a spurious selection change would appear.
    """
    cands = [
        ("model-a", {"quality": 0.95, "tool_support": 1.0, "latency": 0.90}),
        ("mistral/model-b", {"quality": 0.80, "tool_support": 1.0, "latency": 0.80}),
    ]
    seq = [
        _obs(
            provider="google",
            model_id="model-a",
            offset_s=i * 60.0,
            outcome=Outcome.PROVIDER_ERROR,
            http_status=500,
        )
        for i in range(6)
    ]
    for j in range(6):
        seq.append(
            _obs(
                provider="mistral",
                model_id="model-b",
                offset_s=400.0 + j * 60.0,
                outcome=Outcome.SUCCESS,
                decision=_decision(selected="mistral/model-b", candidates=cands),
            )
        )

    rep = replay(seq, min_samples=5, reliability_floor=0.5)

    assert rep.models["google/model-a"].final_multiplier == 0.5
    assert rep.unresolved_candidates == []
    assert rep.changed_selection_count == 0
    assert rep.changed_selections == []
    assert rep.longest_demotion is not None
    assert rep.longest_demotion.model == "google/model-a"
    rec = rep.recovery_by_model["google/model-a"]
    assert rec.recovery_status == "not_recovered"
    assert rec.recovered is False


def test_snapshot_weights_default_and_override_source() -> None:
    """Stored weights are used unless overridden, and the report names the source."""
    quality_cands = [
        ("google/quality", {"quality": 1.0, "tool_support": 0.0, "latency": 0.0}),
        ("mistral/latency", {"quality": 0.0, "tool_support": 0.0, "latency": 1.0}),
    ]
    seq = [
        _obs(
            provider="google",
            model_id="quality",
            offset_s=0.0,
            decision=_decision(
                selected="google/quality",
                candidates=quality_cands,
                weights={"quality": 0.9, "tool_support": 0.0, "latency": 0.1},
            ),
        ),
        _obs(provider="mistral", model_id="latency", offset_s=10.0),
    ]

    stored = replay(seq)
    assert stored.weights_source == "stored"
    assert stored.settings.weights is None
    assert stored.snapshots_without_stored_weights == 0
    assert stored.changed_selection_count == 0

    override = replay(seq, weights=RoutingWeights(quality=0.1, tool_support=0.0, latency=0.9))
    assert override.weights_source == "override"
    assert override.settings.weights is not None
    assert override.settings.weights.quality == 0.1
    assert override.changed_selection_count == 1
    assert override.changed_selections[0].replayed_selected == "mistral/latency"


def test_all_malformed_decisions_exit_nonzero(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Malformed decision rows must not be reported as a clean, empty decision set."""
    db_path = tmp_path / "malformed.db"
    run_migrations(db_path)
    conn = sqlite3.connect(db_path)
    _insert_row(conn, created_at="2026-12-07T12:00:00+00:00")
    _insert_row(
        conn,
        created_at="2026-12-07T12:01:00+00:00",
        decision='{"selected": "google/model-a", "candidates": '
        '[{"model": "google/model-a", "components": {"quality": 1.0}}]}',
    )
    conn.commit()
    conn.close()

    assert main(["--db", str(db_path), "--min-samples", "1"]) == 1
    captured = capsys.readouterr()
    assert "refusing" in captured.err
    assert str(db_path) in captured.err


def test_cli_weights_and_recovery_threshold_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The CLI parses weight and threshold overrides and rejects invalid weights."""
    db_path = tmp_path / "flags.db"
    run_migrations(db_path)
    conn = sqlite3.connect(db_path)
    _insert_row(conn, created_at="2026-12-07T12:00:00+00:00")
    conn.commit()
    conn.close()

    assert (
        main(
            [
                "--db",
                str(db_path),
                "--min-samples",
                "1",
                "--weights",
                "quality=0.8,tool_support=0.1,latency=0.1",
                "--recovery-threshold",
                "0.8",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["weights_source"] == "override"
    assert payload["settings"]["weights"] == {
        "quality": 0.8,
        "tool_support": 0.1,
        "latency": 0.1,
    }
    assert payload["settings"]["recovery_success_threshold"] == 0.8

    assert main(["--db", str(db_path), "--weights", "bogus=1.0"]) == 2
    assert "Invalid replay settings" in capsys.readouterr().err
