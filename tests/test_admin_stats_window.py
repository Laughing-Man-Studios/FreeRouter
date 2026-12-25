"""Tests for GET /admin/v1/stats?window=... analytics rollups and percentiles."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from free_router.api.main import create_app
from free_router.core.telemetry import Observation, Outcome
from free_router.db.engine import init_db_engine
from free_router.telemetry.persistence import TelemetryStore

ADMIN_TOKEN = "test-admin-token-stats-123456"
AUTH = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


async def test_stats_window_empty_and_populated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "stats.db"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
models:
  - id: google/gemini-test
    provider: google
    provider_id: gemini-test
    capabilities:
      context_window: {value: 32000, provenance: published, source: "https://example.com"}
      supports_streaming: {value: true, provenance: published, source: "https://example.com"}
      supports_tools: {value: true, provenance: published, source: "https://example.com"}
      supports_vision: {value: false, provenance: published, source: "https://example.com"}
      supports_json_schema: {value: true, provenance: published, source: "https://example.com"}
    routing: {quality: 80, latency_ms: 400}
    key_aliases: [primary]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "fake-google-key")

    with TestClient(create_app()) as client:
        # Empty history is zero-division safe
        empty = client.get("/admin/v1/stats?window=1h", headers=AUTH)
        assert empty.status_code == 200
        es = empty.json()["summary"]
        assert es["total_requests"] == 0
        assert es["requests_per_minute"] == 0.0
        assert es["latency"]["p50_ms"] is None
        assert es["latency"]["p95_ms"] is None

    engine = await init_db_engine(db_path)
    store = TelemetryStore(engine)
    now = datetime.now(UTC)
    for mins_ago, lat, res_t, act_t in [
        (10, 100.0, 120, 100),
        (20, 200.0, 100, 100),
        (30, 300.0, 110, 100),
        (180, 999.0, 200, 100),  # outside 1h, inside 24h
    ]:
        await store.record_observation(
            Observation(
                provider="google",
                model_id="gemini-test",
                outcome=Outcome.SUCCESS,
                recorded_at=now - timedelta(minutes=mins_ago),
                latency_ms=lat,
                reserved_tokens=res_t,
                actual_tokens=act_t,
            )
        )
    await engine.dispose()

    with TestClient(create_app()) as client:
        # Omitting window preserves M6 shape
        legacy = client.get("/admin/v1/stats", headers=AUTH)
        assert legacy.status_code == 200
        ls = legacy.json()["summary"]
        assert ls["total_requests"] == 4
        assert "window" not in ls

        # 1h window includes 3 samples [100, 200, 300]
        w1h = client.get("/admin/v1/stats?window=1h", headers=AUTH)
        assert w1h.status_code == 200
        s1h = w1h.json()["summary"]
        assert s1h["total_requests"] == 3
        assert s1h["latency"]["p50_ms"] == 200.0
        assert s1h["latency"]["p95_ms"] == pytest.approx(290.0)
        assert s1h["token_estimation"]["samples"] == 3
        assert s1h["token_estimation"]["avg_error_ratio"] == pytest.approx(0.1)

        # 24h window includes all 4
        w24h = client.get("/admin/v1/stats?window=24h", headers=AUTH)
        assert w24h.status_code == 200
        assert w24h.json()["summary"]["total_requests"] == 4


async def test_stats_all_7d_30d_windows_and_invalid_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extended windows select the right samples and reject unknown values."""
    db_path = tmp_path / "stats-windows.db"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
models:
  - id: google/gemini-test
    provider: google
    provider_id: gemini-test
    capabilities:
      context_window: {value: 32000, provenance: published, source: "https://example.com"}
      supports_streaming: {value: true, provenance: published, source: "https://example.com"}
      supports_tools: {value: true, provenance: published, source: "https://example.com"}
      supports_vision: {value: false, provenance: published, source: "https://example.com"}
      supports_json_schema: {value: true, provenance: published, source: "https://example.com"}
    routing: {quality: 80, latency_ms: 400}
    key_aliases: [primary]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "fake-google-key")

    engine = await init_db_engine(db_path)
    store = TelemetryStore(engine)
    now = datetime.now(UTC)
    for days_ago, lat in ((2, 100.0), (10, 200.0), (40, 300.0)):
        await store.record_observation(
            Observation(
                provider="google",
                model_id="gemini-test",
                outcome=Outcome.SUCCESS,
                recorded_at=now - timedelta(days=days_ago),
                latency_ms=lat,
            )
        )
    await engine.dispose()

    with TestClient(create_app()) as client:
        expected = {"7d": 1, "30d": 2, "all": 3}
        for window, count in expected.items():
            response = client.get(f"/admin/v1/stats?window={window}", headers=AUTH)
            assert response.status_code == 200, (window, response.text)
            summary = response.json()["summary"]
            assert summary["total_requests"] == count, window

        for bad_window in ("5m", "year", ""):
            response = client.get(f"/admin/v1/stats?window={bad_window}", headers=AUTH)
            assert response.status_code == 422, (bad_window, response.text)
            assert response.json()["error"]["code"] == "validation_error"
