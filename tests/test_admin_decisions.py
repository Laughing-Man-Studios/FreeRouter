"""Tests for bounded request_id, enriched DecisionSnapshot, and /admin/v1/decisions."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from free_router.api.main import create_app
from free_router.core.logging import is_valid_request_id, normalize_request_id
from free_router.core.telemetry import Observation, Outcome
from free_router.db.engine import init_db_engine
from free_router.providers.google.adapter import GOOGLE_API_BASE
from free_router.telemetry.persistence import TelemetryStore

ADMIN_TOKEN = "test-admin-token-decisions-123456"
AUTH = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
GENERATE_URL = f"{GOOGLE_API_BASE}/v1beta/models/gemini-3.5-flash-lite:generateContent"

TELEMETRY_CONFIG = """
routing:
  weights: {quality: 0.6, tool_support: 0.3, latency: 0.1}
  latency_ceiling_ms: 5000
telemetry:
  half_life_seconds: 3600
  min_samples: 5
  reliability_floor: 0.5
  retention_days: 30
  max_observations: 10000
models:
  - id: google/gemini-3.5-flash-lite
    provider: google
    provider_id: gemini-3.5-flash-lite
    capabilities:
      context_window: {value: 32000, provenance: published, source: "https://example.com"}
      supports_streaming: {value: true, provenance: published, source: "https://example.com"}
      supports_tools: {value: true, provenance: published, source: "https://example.com"}
      supports_vision: {value: false, provenance: published, source: "https://example.com"}
      supports_json_schema: {value: true, provenance: published, source: "https://example.com"}
    routing: {quality: 80, latency_ms: 400}
    key_aliases: [primary]
"""

GEMINI_BODY = {
    "candidates": [
        {
            "content": {"parts": [{"text": "ok"}], "role": "model"},
            "finishReason": "STOP",
            "index": 0,
        }
    ],
    "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1, "totalTokenCount": 3},
}


def test_request_id_validation_and_normalization() -> None:
    assert is_valid_request_id("req-123._:abc")
    assert not is_valid_request_id("")
    assert not is_valid_request_id("a" * 129)
    assert not is_valid_request_id("bad id with spaces")
    assert not is_valid_request_id("bad\nid")

    assert normalize_request_id("trace-ok-1") == "trace-ok-1"
    replaced = normalize_request_id("bad\nheader")
    assert len(replaced) == 32
    assert is_valid_request_id(replaced)


async def test_decisions_list_detail_filters_and_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "decisions.db"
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
routing:
  weights: {quality: 0.6, tool_support: 0.3, latency: 0.1}
  latency_ceiling_ms: 5000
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
    modern_decision = {
        "requested": "free",
        "selected": "google/gemini-test",
        "score": 0.91,
        "weights": {"quality": 0.6, "tool_support": 0.3, "latency": 0.1},
        "contributions": {"quality": 0.48, "tool_support": 0.3, "latency": 0.13},
        "estimates": {"enabled": False},
        "candidates": [
            {
                "model": "google/gemini-test",
                "score": 0.91,
                "components": {"quality": 0.8, "tool_support": 1.0, "latency": 0.92},
                "contributions": {"quality": 0.48, "tool_support": 0.3, "latency": 0.13},
                "observed": {
                    "reliability": 1.0,
                    "multiplier": 1.0,
                    "latency_ms": 400.0,
                    "latency_source": "prior",
                    "samples": 0,
                    "latency_samples": 0,
                },
            }
        ],
        "excluded": [{"model": "other/m", "reason": "tools", "detail": "unsupported"}],
    }
    legacy_decision = {
        "weights": {"quality": 0.6, "tool_support": 0.3, "latency": 0.1},
        "candidates": [],
        "selected": "legacy/model",
    }
    await store.record_observation(
        Observation(
            provider="google",
            model_id="gemini-test",
            outcome=Outcome.SUCCESS,
            recorded_at=now,
            latency_ms=250.0,
            decision=modern_decision,
            request_id="req-modern-1",
        )
    )
    await store.record_observation(
        Observation(
            provider="google",
            model_id="gemini-test",
            outcome=Outcome.SUCCESS,
            recorded_at=now - timedelta(minutes=5),
            latency_ms=300.0,
            decision=legacy_decision,
            request_id=None,
        )
    )
    await store.record_observation(
        Observation(
            provider="google",
            model_id="gemini-test",
            outcome=Outcome.SUCCESS,
            recorded_at=now - timedelta(minutes=1),
            latency_ms=100.0,
            decision=None,
            request_id="req-explicit-1",
        )
    )
    await engine.dispose()

    with TestClient(create_app()) as client:
        # Unauthenticated rejected
        assert client.get("/admin/v1/decisions").status_code == 401

        # List returns only non-null decision rows (modern + legacy), newest first
        res = client.get("/admin/v1/decisions", headers=AUTH)
        assert res.status_code == 200
        body = res.json()
        assert body["total"] == 2
        assert len(body["items"]) == 2
        assert body["items"][0]["request_id"] == "req-modern-1"
        assert body["items"][0]["legacy"] is False
        assert body["items"][0]["excluded_count"] == 1
        assert body["items"][1]["request_id"] is None
        assert body["items"][1]["legacy"] is True
        assert body["items"][1]["excluded_count"] is None

        # Filter by request_id excludes legacy NULL row
        by_req = client.get("/admin/v1/decisions?request_id=req-modern-1", headers=AUTH)
        assert by_req.status_code == 200
        assert by_req.json()["total"] == 1

        # Filter by selected model matches decision.selected (not literal 'free')
        by_model = client.get("/admin/v1/decisions?model=google/gemini-test", headers=AUTH)
        assert by_model.json()["total"] == 1
        assert client.get("/admin/v1/decisions?model=free", headers=AUTH).json()["total"] == 0

        # Detail for legacy returns null for missing modern fields
        legacy_id = body["items"][1]["id"]
        leg_detail = client.get(f"/admin/v1/decisions/{legacy_id}", headers=AUTH)
        assert leg_detail.status_code == 200
        leg_json = leg_detail.json()
        assert leg_json["legacy"] is True
        assert leg_json["decision"]["excluded"] is None
        assert leg_json["decision"]["contributions"] is None
        assert leg_json["decision"]["requested"] is None

        # Unknown and explicit-model rows return 404 decision_not_found
        assert client.get("/admin/v1/decisions/9999", headers=AUTH).status_code == 404
        assert client.get("/admin/v1/decisions/3", headers=AUTH).status_code == 404

        # Validation 422s
        assert (
            client.get("/admin/v1/decisions?request_id=bad%20id", headers=AUTH).status_code == 422
        )
        assert (
            client.get("/admin/v1/decisions?since=2026-12-01T00:00:00", headers=AUTH).status_code
            == 422
        )
        assert (
            client.get(
                "/admin/v1/decisions?since=2026-12-10T00:00:00Z&until=2026-12-01T00:00:00Z",
                headers=AUTH,
            ).status_code
            == 422
        )


async def test_decisions_tolerate_malformed_and_non_object_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed legacy decision text must not raise a JSON decode 500."""
    db_path = tmp_path / "malformed.db"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(TELEMETRY_CONFIG, encoding="utf-8")
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "fake-google-key")

    engine = await init_db_engine(db_path)
    await engine.dispose()

    now = datetime.now(UTC)
    conn = sqlite3.connect(db_path)
    try:
        rows = [
            ("req-bad-json", now.isoformat(), "{bad json"),
            ("req-array-json", (now - timedelta(seconds=1)).isoformat(), "[1,2]"),
        ]
        conn.executemany(
            """
            INSERT INTO telemetry_observations (
                request_id, created_at, provider, model_id, outcome, http_status,
                latency_ms, ttfb_ms, tool_requested, tool_valid,
                structured_requested, structured_valid, reserved_tokens,
                actual_tokens, decision
            ) VALUES (?, ?, 'google', 'gemini-test', 'success', 200, 10.0, NULL,
                      0, NULL, 0, NULL, 5, 5, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()

    with TestClient(create_app()) as client:
        listed = client.get("/admin/v1/decisions", headers=AUTH)
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert body["total"] == 2
        assert [item["request_id"] for item in body["items"]] == [
            "req-bad-json",
            "req-array-json",
        ]
        for item in body["items"]:
            assert item["legacy"] is True
            assert item["selected"] is None
            assert item["score"] is None
            assert item["excluded_count"] is None

            detail = client.get(f"/admin/v1/decisions/{item['id']}", headers=AUTH)
            assert detail.status_code == 200, detail.text
            detail_body = detail.json()
            assert detail_body["legacy"] is True
            assert detail_body["decision"] is None

        # The selected-model SQL expression must also stay tolerant of bad JSON.
        filtered = client.get("/admin/v1/decisions?model=anything", headers=AUTH)
        assert filtered.status_code == 200
        assert filtered.json()["total"] == 0


@respx.mock
def test_request_id_is_echoed_normalized_and_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inbound X-Request-ID reaches the response header and stored observation."""
    db_path = tmp_path / "request-id.db"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(TELEMETRY_CONFIG, encoding="utf-8")
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "fake-google-key")

    respx.post(GENERATE_URL).mock(return_value=httpx.Response(200, json=GEMINI_BODY))
    payload = {
        "model": "free",
        "messages": [{"role": "user", "content": "hi"}],
    }

    with TestClient(create_app()) as client:
        valid = client.post(
            "/v1/chat/completions",
            json=payload,
            headers={"X-Request-ID": "trace-ok-1"},
        )
        assert valid.status_code == 200, valid.text
        assert valid.headers["X-Request-ID"] == "trace-ok-1"

        invalid = client.post(
            "/v1/chat/completions",
            json=payload,
            headers={"X-Request-ID": "bad/request-id"},
        )
        assert invalid.status_code == 200, invalid.text
        normalized = invalid.headers["X-Request-ID"]
        assert normalized != "bad/request-id"
        assert len(normalized) == 32
        assert is_valid_request_id(normalized)

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT request_id, decision FROM telemetry_observations ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    assert [row[0] for row in rows] == ["trace-ok-1", normalized]
    for _, raw_decision in rows:
        decision = json.loads(raw_decision)
        assert decision["requested"] == "free"
        assert decision["selected"] == "google/gemini-3.5-flash-lite"
