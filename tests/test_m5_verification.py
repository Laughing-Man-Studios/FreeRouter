"""M5 Batch 4 deterministic acceptance verification suite (T107).

Every acceptance scenario in ``specs/006-adaptive-router/spec.md`` (Scenarios 1–15)
has a named test exercising the full application stack (``create_app``,
``TestClient``, ``respx`` HTTP mocking, and real SQLite persistence), plus
deterministic fake-provider tests for timeout, invalid JSON, empty completion,
streamed invalid tool-call reassembly, and client abort.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from conftest import LogRecorder, capabilities_yaml
from fastapi.testclient import TestClient

from free_router.api.main import create_app
from free_router.core.config import ConfigError
from free_router.providers.google.adapter import GOOGLE_API_BASE
from free_router.providers.mistral.adapter import MISTRAL_API_BASE, MISTRAL_CHAT_PATH
from free_router.telemetry.replay import (
    load_observations_from_db,
    replay,
)
from free_router.telemetry.replay import (
    main as replay_main,
)

FLASH_MODEL = "google/gemini-3.5-flash-lite"
PRO_MODEL = "google/gemini-3.5-pro"
MISTRAL_MODEL = "mistral/ministral-3b-2512"

FLASH_URL = f"{GOOGLE_API_BASE}/v1beta/models/gemini-3.5-flash-lite:generateContent"
PRO_URL = f"{GOOGLE_API_BASE}/v1beta/models/gemini-3.5-pro:generateContent"
MISTRAL_URL = f"{MISTRAL_API_BASE}{MISTRAL_CHAT_PATH}"


def _gemini_ok(text: str = "hello from gemini") -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"parts": [{"text": text}], "role": "model"},
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 4,
            "candidatesTokenCount": 3,
            "totalTokenCount": 7,
        },
    }


def _mistral_tool_call_ok(arguments: str = '{"city": "Paris"}') -> dict[str, Any]:
    return {
        "id": "cmpl-mistral-1",
        "model": "ministral-3b-2512",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "get_weather", "arguments": arguments},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _routing_block(*, latency_ceiling_ms: int = 5000) -> str:
    return (
        "routing:\n"
        "  weights:\n"
        "    quality: 0.60\n"
        "    tool_support: 0.30\n"
        "    latency: 0.10\n"
        f"  latency_ceiling_ms: {latency_ceiling_ms}\n"
    )


def _telemetry_block(
    *,
    half_life_seconds: float = 3600.0,
    min_samples: int = 5,
    reliability_floor: float = 0.5,
    retention_days: int = 30,
    max_observations: int = 10_000,
) -> str:
    return (
        "telemetry:\n"
        f"  half_life_seconds: {half_life_seconds}\n"
        f"  min_samples: {min_samples}\n"
        f"  reliability_floor: {reliability_floor}\n"
        f"  retention_days: {retention_days}\n"
        f"  max_observations: {max_observations}\n"
    )


def _model_entry(
    model_id: str,
    *,
    provider: str = "google",
    provider_id: str = "gemini-3.5-flash-lite",
    quality: int = 75,
    latency_ms: int = 1200,
    tools: bool = True,
    json_schema: bool = True,
) -> str:
    extra_caps = ""
    if json_schema:
        extra_caps = (
            "      supports_vision:\n"
            "        value: false\n"
            "        provenance: assumed\n"
            "      supports_json_schema:\n"
            "        value: true\n"
            "        provenance: measured\n"
            '        source: "test measurement, json, 2026-11-19"\n'
        )
    caps = capabilities_yaml(
        tools=tools,
        tools_provenance="measured" if tools else "assumed",
    )
    if json_schema:
        # Replace the default assumed json_schema/vision block with measured json_schema.
        marker = "      supports_vision:\n"
        prefix, _rest = caps.split(marker, maxsplit=1)
        caps = prefix + extra_caps + "    fallback_models: []\n"
    return (
        f'  - id: "{model_id}"\n'
        f'    provider: "{provider}"\n'
        f'    provider_id: "{provider_id}"\n'
        "    routing:\n"
        f"      quality: {quality}\n"
        f"      latency_ms: {latency_ms}\n" + caps
    )


def _two_google_models_yaml(
    *,
    half_life_seconds: float = 3600.0,
    min_samples: int = 5,
    reliability_floor: float = 0.5,
    retention_days: int = 30,
    max_observations: int = 10_000,
    latency_ceiling_ms: int = 5000,
    include_telemetry: bool = True,
) -> str:
    telemetry = (
        _telemetry_block(
            half_life_seconds=half_life_seconds,
            min_samples=min_samples,
            reliability_floor=reliability_floor,
            retention_days=retention_days,
            max_observations=max_observations,
        )
        if include_telemetry
        else ""
    )
    return (
        _routing_block(latency_ceiling_ms=latency_ceiling_ms)
        + telemetry
        + "models:\n"
        + _model_entry(
            PRO_MODEL,
            provider="google",
            provider_id="gemini-3.5-pro",
            quality=95,
            latency_ms=500,
        )
        + _model_entry(
            FLASH_MODEL,
            provider="google",
            provider_id="gemini-3.5-flash-lite",
            quality=70,
            latency_ms=1000,
        )
    )


def _setup_app(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    yaml_text: str,
    *,
    db_name: str = "m5_verify.db",
    mistral_key: bool = False,
) -> Path:
    db_path = tmp_path / db_name
    write_config(yaml_text)
    set_api_key()
    if mistral_key:
        monkeypatch.setenv("MISTRAL_KEY_PRIMARY", "test-mistral-key-primary")
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    return db_path


def _fetch_all(db_path: Path, query: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(query).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ==============================================================================
# Spec Scenarios 1–15
# ==============================================================================


@respx.mock
def test_scenario_1_successful_completion_updates_estimate(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 1: Successful completion records 'success' and stores no content."""
    yaml_text = (
        _routing_block()
        + _telemetry_block(min_samples=5)
        + "models:\n"
        + _model_entry(FLASH_MODEL, quality=75, latency_ms=1200)
    )
    db_path = _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(FLASH_URL).mock(
        return_value=httpx.Response(200, json=_gemini_ok("SENTINEL_COMPLETION_TEXT"))
    )

    with TestClient(create_app()) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={
                "model": "free",
                "messages": [{"role": "user", "content": "SENTINEL_PROMPT_TEXT"}],
            },
        )
        assert resp.status_code == 200

    obs_rows = _fetch_all(db_path, "SELECT * FROM telemetry_observations")
    agg_rows = _fetch_all(db_path, "SELECT * FROM telemetry_aggregates")
    assert len(obs_rows) == 1
    assert obs_rows[0]["outcome"] == "success"
    assert obs_rows[0]["http_status"] == 200
    assert obs_rows[0]["latency_ms"] > 0
    assert obs_rows[0]["actual_tokens"] == 7
    assert obs_rows[0]["reserved_tokens"] > 0

    assert len(agg_rows) == 1
    assert agg_rows[0]["outcome_samples"] == 1
    assert agg_rows[0]["latency_samples"] == 1
    assert agg_rows[0]["success_rate"] == pytest.approx(1.0)
    assert agg_rows[0]["quota_samples"] == 1

    dumped = json.dumps({"obs": obs_rows, "agg": agg_rows})
    assert "SENTINEL_PROMPT_TEXT" not in dumped
    assert "SENTINEL_COMPLETION_TEXT" not in dumped


@respx.mock
def test_scenario_2_below_sample_floor_ranking_unchanged(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 2: Below min_samples, multiplier is 1.0 and M4 winner holds."""
    yaml_text = _two_google_models_yaml(min_samples=5)
    _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(PRO_URL).mock(
        side_effect=[
            httpx.Response(500, text="err"),
            httpx.Response(500, text="err"),
            httpx.Response(500, text="err"),
            httpx.Response(500, text="err"),
            httpx.Response(200, json=_gemini_ok("pro ok")),
        ]
    )

    recorder = LogRecorder()
    root = logging.getLogger()
    with TestClient(create_app()) as client:
        root.addHandler(recorder.handler)
        root.setLevel(logging.INFO)
        try:
            for _ in range(4):
                r = client.post(
                    "/v1/chat/completions",
                    json={"model": PRO_MODEL, "messages": [{"role": "user", "content": "hi"}]},
                )
                assert r.status_code == 502

            free_resp = client.post(
                "/v1/chat/completions",
                json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert free_resp.status_code == 200
            assert free_resp.json()["model"] == PRO_MODEL
        finally:
            root.removeHandler(recorder.handler)
            recorder.close()

    decisions = [r for r in recorder.records if r.get("event") == "routing_decision"]
    assert len(decisions) == 1
    pro_cand = next(c for c in decisions[0]["candidates"] if c["model"] == PRO_MODEL)
    assert pro_cand["observed"]["multiplier"] == 1.0
    assert pro_cand["observed"]["latency_source"] == "prior"
    assert pro_cand["observed"]["samples"] == 0
    assert pro_cand["observed"]["latency_samples"] == 0


@respx.mock
def test_scenario_3_sustained_failures_demote_model(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 3: Sustained failures demote higher-base Model A below Model B."""
    yaml_text = _two_google_models_yaml(min_samples=5, reliability_floor=0.5)
    _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(PRO_URL).mock(return_value=httpx.Response(500, text="err"))
    respx.post(FLASH_URL).mock(return_value=httpx.Response(200, json=_gemini_ok("flash ok")))

    recorder = LogRecorder()
    root = logging.getLogger()
    with TestClient(create_app()) as client:
        root.addHandler(recorder.handler)
        root.setLevel(logging.INFO)
        try:
            for _ in range(5):
                r = client.post(
                    "/v1/chat/completions",
                    json={"model": PRO_MODEL, "messages": [{"role": "user", "content": "hi"}]},
                )
                assert r.status_code == 502

            free_resp = client.post(
                "/v1/chat/completions",
                json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert free_resp.status_code == 200
            assert free_resp.json()["model"] == FLASH_MODEL
        finally:
            root.removeHandler(recorder.handler)
            recorder.close()

    decisions = [r for r in recorder.records if r.get("event") == "routing_decision"]
    assert len(decisions) == 1
    by_model = {c["model"]: c for c in decisions[0]["candidates"]}
    assert by_model[PRO_MODEL]["observed"]["multiplier"] == 0.5
    assert by_model[FLASH_MODEL]["score"] > by_model[PRO_MODEL]["score"]


@respx.mock
def test_scenario_4_rate_limit_429_does_not_lower_reliability(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 4: A 429 records 'rate_limited' and leaves reliability unchanged."""
    yaml_text = (
        _routing_block()
        + _telemetry_block(min_samples=2)
        + "models:\n"
        + _model_entry(FLASH_MODEL, quality=75, latency_ms=1200)
    )
    db_path = _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(FLASH_URL).mock(
        side_effect=[
            httpx.Response(200, json=_gemini_ok()),
            httpx.Response(200, json=_gemini_ok()),
            httpx.Response(429, headers={"Retry-After": "30"}, text="rate limited"),
        ]
    )

    with TestClient(create_app()) as client:
        for _ in range(2):
            assert (
                client.post(
                    "/v1/chat/completions",
                    json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
                ).status_code
                == 200
            )
        r429 = client.post(
            "/v1/chat/completions",
            json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r429.status_code == 429
        assert client.app.state.dispatcher.cooldown.is_cooling("google", "gemini-3.5-flash-lite")  # type: ignore[attr-defined]

    obs_rows = _fetch_all(db_path, "SELECT outcome FROM telemetry_observations ORDER BY id ASC")
    agg_rows = _fetch_all(db_path, "SELECT outcome_samples, success_rate FROM telemetry_aggregates")
    assert [r["outcome"] for r in obs_rows] == ["success", "success", "rate_limited"]
    assert agg_rows[0]["outcome_samples"] == 2
    assert agg_rows[0]["success_rate"] == pytest.approx(1.0)


@respx.mock
def test_scenario_5_provider_5xx_lowers_reliability_without_exclusion(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 5: A 5xx records 'provider_error', lowers reliability, never excludes."""
    yaml_text = (
        _routing_block()
        + _telemetry_block(min_samples=2, reliability_floor=0.5)
        + "models:\n"
        + _model_entry(FLASH_MODEL, quality=75, latency_ms=1200)
    )
    db_path = _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(FLASH_URL).mock(return_value=httpx.Response(500, text="boom"))

    recorder = LogRecorder()
    root = logging.getLogger()
    with TestClient(create_app()) as client:
        root.addHandler(recorder.handler)
        root.setLevel(logging.INFO)
        try:
            for _ in range(2):
                r = client.post(
                    "/v1/chat/completions",
                    json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
                )
                assert r.status_code == 502

            respx.post(FLASH_URL).mock(
                return_value=httpx.Response(200, json=_gemini_ok("recovered"))
            )
            # Sole model is still selected (down-weighted, not excluded).
            ok_resp = client.post(
                "/v1/chat/completions",
                json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert ok_resp.status_code == 200
            assert ok_resp.json()["model"] == FLASH_MODEL
        finally:
            root.removeHandler(recorder.handler)
            recorder.close()

    decisions = [r for r in recorder.records if r.get("event") == "routing_decision"]
    assert decisions[-1]["candidates"][0]["observed"]["multiplier"] == 0.5
    obs_rows = _fetch_all(db_path, "SELECT outcome FROM telemetry_observations ORDER BY id ASC")
    assert obs_rows[0]["outcome"] == "provider_error"
    assert obs_rows[1]["outcome"] == "provider_error"


@respx.mock
def test_scenario_6_recovery_follows_sustained_successes(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 6: Sustained successes raise reliability and multiplier toward 1.0."""
    yaml_text = _two_google_models_yaml(
        half_life_seconds=0.1,
        min_samples=2,
        reliability_floor=0.5,
    )
    _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(PRO_URL).mock(return_value=httpx.Response(500, text="err"))
    respx.post(FLASH_URL).mock(return_value=httpx.Response(200, json=_gemini_ok("flash ok")))

    with TestClient(create_app()) as client:
        for _ in range(2):
            assert (
                client.post(
                    "/v1/chat/completions",
                    json={"model": PRO_MODEL, "messages": [{"role": "user", "content": "hi"}]},
                ).status_code
                == 502
            )

        # Free currently demotes pro and picks flash-lite.
        assert (
            client.post(
                "/v1/chat/completions",
                json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
            ).json()["model"]
            == FLASH_MODEL
        )

        respx.post(PRO_URL).mock(return_value=httpx.Response(200, json=_gemini_ok("pro back")))
        # Drive sustained successes on pro across several short half-lives.
        for _ in range(6):
            time.sleep(0.15)
            assert (
                client.post(
                    "/v1/chat/completions",
                    json={"model": PRO_MODEL, "messages": [{"role": "user", "content": "hi"}]},
                ).status_code
                == 200
            )

        est = client.app.state.telemetry_recorder.estimates_for("google", "gemini-3.5-pro")  # type: ignore[attr-defined]
        assert est is not None
        assert est.success_rate is not None and est.success_rate > 0.95

        # No manual reset: free now selects pro again.
        recovered = client.post(
            "/v1/chat/completions",
            json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert recovered.status_code == 200
        assert recovered.json()["model"] == PRO_MODEL


@respx.mock
def test_scenario_7_observed_latency_replaces_prior_after_floor(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 7: Latency source switches from 'prior' to 'observed' at floor."""
    yaml_text = (
        _routing_block(latency_ceiling_ms=500)
        + _telemetry_block(min_samples=3)
        + "models:\n"
        + _model_entry(FLASH_MODEL, quality=75, latency_ms=10)
    )
    _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)

    def _slow_response(_request: httpx.Request) -> httpx.Response:
        time.sleep(0.06)
        return httpx.Response(200, json=_gemini_ok())

    respx.post(FLASH_URL).mock(side_effect=_slow_response)

    recorder = LogRecorder()
    root = logging.getLogger()
    with TestClient(create_app()) as client:
        root.addHandler(recorder.handler)
        root.setLevel(logging.INFO)
        try:
            for _ in range(4):
                r = client.post(
                    "/v1/chat/completions",
                    json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
                )
                assert r.status_code == 200
        finally:
            root.removeHandler(recorder.handler)
            recorder.close()

    decisions = [r for r in recorder.records if r.get("event") == "routing_decision"]
    assert len(decisions) == 4
    # Requests 1–3 are below floor at decision time -> prior.
    for i in range(3):
        obs = decisions[i]["candidates"][0]["observed"]
        assert obs["latency_source"] == "prior"
        assert obs["latency_ms"] == 10.0
    # Request 4 sees 3 completed samples -> observed.
    obs4 = decisions[3]["candidates"][0]["observed"]
    assert obs4["latency_source"] == "observed"
    assert obs4["latency_samples"] == 3
    assert obs4["latency_ms"] >= 50.0


@respx.mock
def test_scenario_8_invalid_tool_call_is_structural_failure(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 8: Unparseable tool-call arguments record 'invalid_response'."""
    yaml_text = (
        _routing_block()
        + _telemetry_block(min_samples=1)
        + "models:\n"
        + _model_entry(
            MISTRAL_MODEL,
            provider="mistral",
            provider_id="ministral-3b-2512",
            quality=70,
            latency_ms=1500,
        )
    )
    db_path = _setup_app(
        write_config, set_api_key, tmp_path, monkeypatch, yaml_text, mistral_key=True
    )
    respx.post(MISTRAL_URL).mock(
        return_value=httpx.Response(200, json=_mistral_tool_call_ok("{bad json"))
    )

    with TestClient(create_app()) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={
                "model": "free",
                "messages": [{"role": "user", "content": "weather?"}],
                "tools": [{"type": "function", "function": {"name": "get_weather"}}],
            },
        )
        assert resp.status_code == 200

    obs_rows = _fetch_all(db_path, "SELECT outcome, tool_valid FROM telemetry_observations")
    agg_rows = _fetch_all(
        db_path, "SELECT success_rate, tool_success_rate FROM telemetry_aggregates"
    )
    assert obs_rows[0]["outcome"] == "invalid_response"
    assert obs_rows[0]["tool_valid"] == 0
    assert agg_rows[0]["success_rate"] == pytest.approx(0.0)
    assert agg_rows[0]["tool_success_rate"] == pytest.approx(0.0)


@respx.mock
def test_deterministic_streamed_invalid_tool_call_reassembly(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T107: Streamed fragmented tool call with invalid JSON records 'invalid_response'."""
    yaml_text = (
        _routing_block()
        + _telemetry_block(min_samples=1)
        + "models:\n"
        + _model_entry(
            MISTRAL_MODEL,
            provider="mistral",
            provider_id="ministral-3b-2512",
            quality=70,
            latency_ms=1500,
        )
    )
    db_path = _setup_app(
        write_config, set_api_key, tmp_path, monkeypatch, yaml_text, mistral_key=True
    )
    sse_body = (
        'data: {"choices":[{"index":0,"delta":{"role":"assistant","tool_calls":'
        '[{"index":0,"id":"call_1","function":{"name":"get_weather","arguments":"{\\"city\\":"}}]}}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{"tool_calls":'
        '[{"index":0,"function":{"arguments":"unclosed"}}]},"finish_reason":"tool_calls"}]}\n\n'
        "data: [DONE]\n\n"
    )
    respx.post(MISTRAL_URL).mock(
        return_value=httpx.Response(
            200,
            text=sse_body,
            headers={"content-type": "text/event-stream"},
        )
    )

    with TestClient(create_app()) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={
                "model": "free",
                "stream": True,
                "messages": [{"role": "user", "content": "weather?"}],
                "tools": [{"type": "function", "function": {"name": "get_weather"}}],
            },
        )
        assert resp.status_code == 200

    obs_rows = _fetch_all(db_path, "SELECT outcome, tool_valid FROM telemetry_observations")
    assert obs_rows[0]["outcome"] == "invalid_response"
    assert obs_rows[0]["tool_valid"] == 0


@respx.mock
def test_deterministic_invalid_json_structured_output_is_invalid_response(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T107: Non-JSON completion for json_object records 'invalid_response'."""
    yaml_text = (
        _routing_block()
        + _telemetry_block(min_samples=1)
        + "models:\n"
        + _model_entry(FLASH_MODEL, quality=75, latency_ms=1200)
    )
    db_path = _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(FLASH_URL).mock(
        return_value=httpx.Response(200, json=_gemini_ok("definitely not json"))
    )

    with TestClient(create_app()) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={
                "model": "free",
                "messages": [{"role": "user", "content": "json please"}],
                "response_format": {"type": "json_object"},
            },
        )
        assert resp.status_code == 200

    obs_rows = _fetch_all(db_path, "SELECT outcome, structured_valid FROM telemetry_observations")
    agg_rows = _fetch_all(db_path, "SELECT success_rate FROM telemetry_aggregates")
    assert obs_rows[0]["outcome"] == "invalid_response"
    assert obs_rows[0]["structured_valid"] == 0
    assert agg_rows[0]["success_rate"] == pytest.approx(0.0)


@respx.mock
def test_deterministic_empty_completion_is_invalid_response(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T107: HTTP 200 with empty text and no tool calls records 'invalid_response'."""
    yaml_text = (
        _routing_block()
        + _telemetry_block(min_samples=1)
        + "models:\n"
        + _model_entry(FLASH_MODEL, quality=75, latency_ms=1200)
    )
    db_path = _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(FLASH_URL).mock(return_value=httpx.Response(200, json=_gemini_ok("   ")))

    with TestClient(create_app()) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 200

    obs_rows = _fetch_all(db_path, "SELECT outcome FROM telemetry_observations")
    assert obs_rows[0]["outcome"] == "invalid_response"


@respx.mock
def test_deterministic_timeout_records_failure_and_scored_latency(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T107: Provider timeout records 'timeout', lowers reliability, and updates scored latency."""
    yaml_text = (
        _routing_block()
        + _telemetry_block(min_samples=1)
        + "models:\n"
        + _model_entry(FLASH_MODEL, quality=75, latency_ms=1200)
    )
    db_path = _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(FLASH_URL).mock(side_effect=httpx.ReadTimeout("timed out"))

    with TestClient(create_app()) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 504

    obs_rows = _fetch_all(db_path, "SELECT outcome, latency_ms FROM telemetry_observations")
    agg_rows = _fetch_all(
        db_path, "SELECT outcome_samples, latency_samples, success_rate FROM telemetry_aggregates"
    )
    assert obs_rows[0]["outcome"] == "timeout"
    assert obs_rows[0]["latency_ms"] >= 0
    assert agg_rows[0]["outcome_samples"] == 1
    assert agg_rows[0]["latency_samples"] == 1
    assert agg_rows[0]["success_rate"] == pytest.approx(0.0)


@respx.mock
def test_deterministic_client_abort_records_client_aborted_without_reliability_penalty(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T107: Client abort records 'client_aborted' without lowering reliability."""
    yaml_text = (
        _routing_block()
        + _telemetry_block(min_samples=1)
        + "models:\n"
        + _model_entry(FLASH_MODEL, quality=75, latency_ms=1200)
    )
    db_path = _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    from free_router.providers.google.adapter import GoogleAdapter

    async def _abort(*args: Any, **kwargs: Any) -> Any:
        raise asyncio.CancelledError()

    monkeypatch.setattr(GoogleAdapter, "chat_completion", _abort)

    with TestClient(create_app()) as client, pytest.raises(RuntimeError, match="No response"):
        client.post(
            "/v1/chat/completions",
            json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
        )

    obs_rows = _fetch_all(db_path, "SELECT outcome FROM telemetry_observations")
    agg_rows = _fetch_all(db_path, "SELECT outcome_samples, success_rate FROM telemetry_aggregates")
    assert obs_rows[0]["outcome"] == "client_aborted"
    assert agg_rows[0]["outcome_samples"] == 0
    assert agg_rows[0]["success_rate"] is None


@respx.mock
def test_scenario_9_explicit_model_ignores_estimates_and_still_observes(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 9: Explicit model ignores estimates, emits no decision, and is observed."""
    yaml_text = _two_google_models_yaml(min_samples=2)
    db_path = _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(PRO_URL).mock(return_value=httpx.Response(500, text="err"))

    recorder = LogRecorder()
    root = logging.getLogger()
    with TestClient(create_app()) as client:
        root.addHandler(recorder.handler)
        root.setLevel(logging.INFO)
        try:
            for _ in range(2):
                assert (
                    client.post(
                        "/v1/chat/completions",
                        json={"model": PRO_MODEL, "messages": [{"role": "user", "content": "hi"}]},
                    ).status_code
                    == 502
                )

            respx.post(PRO_URL).mock(
                return_value=httpx.Response(200, json=_gemini_ok("explicit pro ok"))
            )
            explicit_resp = client.post(
                "/v1/chat/completions",
                json={"model": PRO_MODEL, "messages": [{"role": "user", "content": "hi"}]},
            )
            assert explicit_resp.status_code == 200
            assert explicit_resp.json()["model"] == PRO_MODEL
        finally:
            root.removeHandler(recorder.handler)
            recorder.close()

    decisions = [r for r in recorder.records if r.get("event") == "routing_decision"]
    assert decisions == []
    obs_rows = _fetch_all(
        db_path, "SELECT model_id, outcome, decision FROM telemetry_observations ORDER BY id ASC"
    )
    assert len(obs_rows) == 3
    assert obs_rows[-1]["model_id"] == "gemini-3.5-pro"
    assert obs_rows[-1]["outcome"] == "success"
    assert obs_rows[-1]["decision"] in (None, "null")


@respx.mock
def test_scenario_10_persistence_failure_does_not_fail_request(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenario 10: Telemetry write failure leaves response 200, updates memory, and warns once."""
    yaml_text = (
        _routing_block()
        + _telemetry_block(min_samples=1)
        + "models:\n"
        + _model_entry(FLASH_MODEL, quality=75, latency_ms=1200)
    )
    _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(FLASH_URL).mock(return_value=httpx.Response(200, json=_gemini_ok("still ok")))

    recorder = LogRecorder()
    root = logging.getLogger()
    with TestClient(create_app()) as client:
        root.addHandler(recorder.handler)
        root.setLevel(logging.WARNING)
        try:

            async def _boom(*args: Any, **kwargs: Any) -> None:
                raise sqlite3.OperationalError("simulated disk full")

            monkeypatch.setattr(
                client.app.state.telemetry_recorder._store,  # type: ignore[attr-defined]
                "write_observation",
                _boom,
            )
            for _ in range(2):
                resp = client.post(
                    "/v1/chat/completions",
                    json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
                )
                assert resp.status_code == 200
                assert resp.json()["choices"][0]["message"]["content"] == "still ok"

            est = client.app.state.telemetry_recorder.estimates_for(  # type: ignore[attr-defined]
                "google", "gemini-3.5-flash-lite"
            )
            assert est is not None
            assert est.outcome_samples == 2
            assert est.success_rate == pytest.approx(1.0)
        finally:
            root.removeHandler(recorder.handler)
            recorder.close()

    warnings = [r for r in recorder.records if r.get("event") == "telemetry_write_failed"]
    assert len(warnings) == 1


@respx.mock
def test_scenario_11_estimates_survive_restart_and_rank_first_request(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 11: Restart restores aggregates and first post-restart ranking uses them."""
    yaml_text = _two_google_models_yaml(min_samples=3, reliability_floor=0.5)
    _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text, db_name="restart.db")
    respx.post(PRO_URL).mock(return_value=httpx.Response(500, text="err"))
    respx.post(FLASH_URL).mock(return_value=httpx.Response(200, json=_gemini_ok("flash wins")))

    # Process 1: degrade pro below flash-lite, then shut down cleanly.
    with TestClient(create_app()) as client1:
        for _ in range(3):
            assert (
                client1.post(
                    "/v1/chat/completions",
                    json={"model": PRO_MODEL, "messages": [{"role": "user", "content": "hi"}]},
                ).status_code
                == 502
            )

    # Process 2: brand-new app against the same SQLite DB; first free request uses restored state.
    recorder = LogRecorder()
    root = logging.getLogger()
    with TestClient(create_app()) as client2:
        root.addHandler(recorder.handler)
        root.setLevel(logging.INFO)
        try:
            resp = client2.post(
                "/v1/chat/completions",
                json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert resp.status_code == 200
            assert resp.json()["model"] == FLASH_MODEL
        finally:
            root.removeHandler(recorder.handler)
            recorder.close()

    decisions = [r for r in recorder.records if r.get("event") == "routing_decision"]
    assert len(decisions) == 1
    pro_cand = next(c for c in decisions[0]["candidates"] if c["model"] == PRO_MODEL)
    assert pro_cand["observed"]["samples"] == 3
    assert pro_cand["observed"]["reliability"] == 0.0
    assert pro_cand["observed"]["multiplier"] == 0.5


@respx.mock
def test_scenario_12_retention_bounds_history_and_preserves_aggregates(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 12: Retention prunes old and surplus observations while preserving aggregates."""
    yaml_text = (
        _routing_block()
        + _telemetry_block(retention_days=7, max_observations=3)
        + "models:\n"
        + _model_entry(FLASH_MODEL, quality=75, latency_ms=1200)
    )
    db_path = _setup_app(
        write_config, set_api_key, tmp_path, monkeypatch, yaml_text, db_name="retention.db"
    )
    respx.post(FLASH_URL).mock(return_value=httpx.Response(200, json=_gemini_ok()))

    # Seed 1 observation via app startup so migrations/aggregates exist.
    with TestClient(create_app()) as client1:
        assert (
            client1.post(
                "/v1/chat/completions",
                json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
            ).status_code
            == 200
        )

    # Inject 2 expired rows (> 7 days) and 3 additional recent rows (total 6 -> cap is 3).
    conn = sqlite3.connect(db_path)
    try:
        old_ts = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        recent_ts = datetime.now(UTC).isoformat()
        for ts in (old_ts, old_ts, recent_ts, recent_ts, recent_ts):
            conn.execute(
                """
                INSERT INTO telemetry_observations (
                    created_at, provider, model_id, outcome, http_status, latency_ms,
                    tool_requested, structured_requested
                ) VALUES (?, 'google', 'gemini-3.5-flash-lite', 'success', 200, 100.0, 0, 0)
                """,
                (ts,),
            )
        conn.commit()
    finally:
        conn.close()

    # Restart runs restore() -> _prune_safely().
    with TestClient(create_app()):
        pass

    obs_rows = _fetch_all(db_path, "SELECT created_at FROM telemetry_observations")
    agg_rows = _fetch_all(db_path, "SELECT * FROM telemetry_aggregates")
    assert len(obs_rows) == 3
    assert len(agg_rows) == 1


@respx.mock
def test_scenario_13_replay_reads_readonly_and_spends_no_quota(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Scenario 13: Replay reads SQLite read-only, makes zero HTTP calls, reports changes."""
    yaml_text = _two_google_models_yaml(min_samples=2, reliability_floor=0.5)
    db_path = _setup_app(
        write_config, set_api_key, tmp_path, monkeypatch, yaml_text, db_name="replay.db"
    )
    respx.post(PRO_URL).mock(return_value=httpx.Response(500, text="err"))
    respx.post(FLASH_URL).mock(return_value=httpx.Response(200, json=_gemini_ok()))

    with TestClient(create_app()) as client:
        for _ in range(2):
            client.post(
                "/v1/chat/completions",
                json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
            )
        # Third free request sees pro demoted, selects flash-lite.
        r3 = client.post(
            "/v1/chat/completions",
            json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r3.status_code == 200

    # Guard against any HTTP call during replay.
    def _no_http(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Replay must not make outbound HTTP requests")

    monkeypatch.setattr(httpx.Client, "send", _no_http)
    monkeypatch.setattr(httpx.AsyncClient, "send", _no_http)

    before_bytes = db_path.read_bytes()
    observations, skipped_rows, skipped_decisions = load_observations_from_db(db_path)
    assert skipped_rows == 0
    assert skipped_decisions == 0
    report = replay(observations, min_samples=2, reliability_floor=0.95)
    assert report.changed_selection_count >= 1
    assert db_path.read_bytes() == before_bytes

    capsys.readouterr()
    rc = replay_main(["--db", str(db_path), "--min-samples", "2", "--floor", "0.95"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["changed_selection_count"] >= 1


@respx.mock
def test_scenario_14_routing_decision_is_explainable_and_content_free(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 14: routing_decision names multiplier/samples and has no content."""
    yaml_text = _two_google_models_yaml(min_samples=1)
    _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    respx.post(PRO_URL).mock(return_value=httpx.Response(200, json=_gemini_ok("SECRET_COMPLETION")))

    recorder = LogRecorder()
    root = logging.getLogger()
    with TestClient(create_app()) as client:
        root.addHandler(recorder.handler)
        root.setLevel(logging.INFO)
        try:
            resp = client.post(
                "/v1/chat/completions",
                json={
                    "model": "free",
                    "messages": [{"role": "user", "content": "SECRET_PROMPT"}],
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": "SECRET_TOOL_NAME",
                                "description": "SECRET_TOOL_DESC",
                            },
                        }
                    ],
                },
            )
            assert resp.status_code == 200
        finally:
            root.removeHandler(recorder.handler)
            recorder.close()

    decisions = [r for r in recorder.records if r.get("event") == "routing_decision"]
    assert len(decisions) == 1
    rec = decisions[0]
    assert rec["estimates"]["enabled"] is True
    winner = rec["candidates"][0]
    assert "multiplier" in winner["observed"]
    assert "samples" in winner["observed"]
    assert rec["score"] == pytest.approx(
        sum(rec["contributions"].values()) * winner["observed"]["multiplier"], abs=2e-3
    )
    serialised = json.dumps(rec)
    for secret in ("SECRET_PROMPT", "SECRET_COMPLETION", "SECRET_TOOL_NAME", "SECRET_TOOL_DESC"):
        assert secret not in serialised


@respx.mock
def test_scenario_15_telemetry_absent_matches_m4_behaviour(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 15: Without a telemetry block, no rows are written and M4 scoring is unchanged."""
    yaml_text = _two_google_models_yaml(include_telemetry=False)
    db_path = _setup_app(
        write_config, set_api_key, tmp_path, monkeypatch, yaml_text, db_name="no_tele.db"
    )
    respx.post(PRO_URL).mock(return_value=httpx.Response(200, json=_gemini_ok()))

    recorder = LogRecorder()
    root = logging.getLogger()
    with TestClient(create_app()) as client:
        root.addHandler(recorder.handler)
        root.setLevel(logging.INFO)
        try:
            resp = client.post(
                "/v1/chat/completions",
                json={"model": "free", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert resp.status_code == 200
            assert resp.json()["model"] == PRO_MODEL
        finally:
            root.removeHandler(recorder.handler)
            recorder.close()

    assert _fetch_all(db_path, "SELECT * FROM telemetry_observations") == []
    assert _fetch_all(db_path, "SELECT * FROM telemetry_aggregates") == []
    decisions = [r for r in recorder.records if r.get("event") == "routing_decision"]
    assert len(decisions) == 1
    assert decisions[0]["estimates"]["enabled"] is False
    assert decisions[0]["candidates"][0]["observed"]["multiplier"] == 1.0
    assert decisions[0]["candidates"][0]["observed"]["latency_source"] == "prior"


def test_telemetry_unknown_config_key_rejected(
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec §10: Unknown key inside telemetry block is refused at startup naming the key."""
    yaml_text = (
        _routing_block()
        + "telemetry:\n  reliability_flor: 0.5\n"
        + "models:\n"
        + _model_entry(FLASH_MODEL)
    )
    _setup_app(write_config, set_api_key, tmp_path, monkeypatch, yaml_text)
    with pytest.raises(ConfigError, match="reliability_flor"):
        with TestClient(create_app()):
            pass
