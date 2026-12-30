"""Tests for server-side POST /admin/v1/routing/preview."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from free_router.api.main import create_app

ADMIN_TOKEN = "test-admin-token-preview-123456"
AUTH = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


def _write_cfg(path: Path, *, with_routing: bool = True) -> None:
    routing_block = (
        """
routing:
  weights: {quality: 0.6, tool_support: 0.3, latency: 0.1}
  latency_ceiling_ms: 5000
"""
        if with_routing
        else ""
    )
    path.write_text(
        f"""
models:
  - id: google/fast-no-tools
    provider: google
    provider_id: fast-no-tools
    capabilities:
      context_window: {{value: 16000, provenance: published, source: "https://example.com"}}
      supports_streaming: {{value: true, provenance: published, source: "https://example.com"}}
      supports_tools: {{value: false, provenance: published, source: "https://example.com"}}
      supports_vision: {{value: false, provenance: published, source: "https://example.com"}}
      supports_json_schema: {{value: true, provenance: published, source: "https://example.com"}}
    routing: {{quality: 70, latency_ms: 200}}
    key_aliases: [primary]
  - id: google/strong-tools
    provider: google
    provider_id: strong-tools
    capabilities:
      context_window: {{value: 64000, provenance: published, source: "https://example.com"}}
      supports_streaming: {{value: true, provenance: published, source: "https://example.com"}}
      supports_tools: {{value: true, provenance: published, source: "https://example.com"}}
      supports_vision: {{value: false, provenance: published, source: "https://example.com"}}
      supports_json_schema: {{value: true, provenance: published, source: "https://example.com"}}
    routing: {{quality: 90, latency_ms: 1200}}
    key_aliases: [primary]
{routing_block}
""",
        encoding="utf-8",
    )


def test_routing_preview_read_only_and_exclusions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "preview.db"
    cfg_path = tmp_path / "config.yaml"
    _write_cfg(cfg_path, with_routing=True)
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "fake-google-key")

    with TestClient(create_app()) as client:
        rev_before = client.get("/admin/v1/status", headers=AUTH).json()["revision"]
        audit_before = client.get("/admin/v1/audit", headers=AUTH).json()["total"]

        # Preview with tools requirement excludes fast-no-tools
        res = client.post(
            "/admin/v1/routing/preview",
            headers=AUTH,
            json={
                "weights": {"quality": 6, "tool_support": 3, "latency": 1},
                "latency_ceiling_ms": 5000,
                "requirements": {"requires_tools": True, "input_tokens": 100},
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["selected"] == "google/strong-tools"
        assert sum(body["normalized_weights"].values()) == pytest.approx(1.0)
        assert [e["model"] for e in body["excluded"]] == ["google/fast-no-tools"]

        # All-excluded returns 200 with selected: null
        all_exc = client.post(
            "/admin/v1/routing/preview",
            headers=AUTH,
            json={"requirements": {"requires_vision": True}},
        )
        assert all_exc.status_code == 200
        assert all_exc.json()["selected"] is None
        assert all_exc.json()["score"] is None
        assert all_exc.json()["contributions"] is None
        assert all_exc.json()["candidates"] == []
        assert len(all_exc.json()["excluded"]) == 2

        # Zero mutation guaranteed
        assert client.get("/admin/v1/status", headers=AUTH).json()["revision"] == rev_before
        assert client.get("/admin/v1/audit", headers=AUTH).json()["total"] == audit_before

        # Unknown fields and incomplete weights return 422
        assert (
            client.post("/admin/v1/routing/preview", headers=AUTH, json={"extra": 1}).status_code
            == 422
        )
        assert (
            client.post(
                "/admin/v1/routing/preview",
                headers=AUTH,
                json={"weights": {"quality": 1}},
            ).status_code
            == 422
        )


def test_routing_preview_unconfigured_returns_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "no_routing.db"
    cfg_path = tmp_path / "config.yaml"
    _write_cfg(cfg_path, with_routing=False)
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "fake-google-key")

    with TestClient(create_app()) as client:
        res = client.post("/admin/v1/routing/preview", headers=AUTH, json={})
        assert res.status_code == 422
        assert res.json()["error"]["code"] == "routing_not_configured"


FAST_MODEL = "google/fast-no-tools"
STRONG_MODEL = "google/strong-tools"
FAST_URL = "https://generativelanguage.googleapis.com/v1beta/models/fast-no-tools:generateContent"
STRONG_URL = "https://generativelanguage.googleapis.com/v1beta/models/strong-tools:generateContent"
GEMINI_OK = {
    "candidates": [
        {
            "content": {"parts": [{"text": "ok"}], "role": "model"},
            "finishReason": "STOP",
            "index": 0,
        }
    ]
}


def _setup_preview_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, name: str, with_routing: bool = True
) -> None:
    cfg_path = tmp_path / f"{name}.yaml"
    _write_cfg(cfg_path, with_routing=with_routing)
    monkeypatch.setenv("ROUTER_DB_PATH", str(tmp_path / f"{name}.db"))
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "fake-google-key")


def _preview(client: TestClient, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    response = client.post("/admin/v1/routing/preview", headers=AUTH, json=payload or {})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _excluded_reasons(body: dict[str, Any]) -> dict[str, str]:
    excluded = body["excluded"]
    assert isinstance(excluded, list)
    return {str(item["model"]): str(item["reason"]) for item in excluded}


@respx.mock
def test_routing_preview_matches_dispatch_capacity_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preview excludes disabled, quota-exhausted, and cooling models like dispatch."""
    _setup_preview_app(tmp_path, monkeypatch, name="preview-capacity")

    with TestClient(create_app()) as client:
        disabled = client.put(
            "/admin/v1/providers/google",
            headers=AUTH,
            json={"enabled": False, "expected_revision": 0},
        )
        assert disabled.status_code == 200, disabled.text

        disabled_preview = _preview(client)
        assert disabled_preview["selected"] is None
        assert _excluded_reasons(disabled_preview) == {
            FAST_MODEL: "no_quota",
            STRONG_MODEL: "no_quota",
        }
        assert all(
            "disabled by administrative policy" in item["detail"]
            for item in disabled_preview["excluded"]
        )

        with respx.mock:
            respx.post(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                "fast-no-tools:generateContent"
            ).mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "candidates": [
                            {
                                "content": {"parts": [{"text": "ok"}]},
                                "finishReason": "STOP",
                            }
                        ]
                    },
                )
            )
            hc = client.post(
                "/admin/v1/providers/google/health-check",
                headers=AUTH,
                json={"model_id": FAST_MODEL, "check_completion": True},
            )
            assert hc.status_code == 200, hc.text
            assert hc.json()["gating_eligible"] is True

        enabled = client.put(
            "/admin/v1/providers/google",
            headers=AUTH,
            json={"enabled": True, "expected_revision": 1},
        )
        assert enabled.status_code == 200, enabled.text

        quota_set = client.put(
            f"/admin/v1/quotas/models/{FAST_MODEL}",
            headers=AUTH,
            json={
                "quota": [
                    {
                        "resource": "requests",
                        "limit": 1,
                        "window_seconds": 60,
                        "provenance": "measured",
                    }
                ],
                "expected_revision": 2,
            },
        )
        assert quota_set.status_code == 200, quota_set.text

        respx.post(FAST_URL).mock(return_value=httpx.Response(200, json=GEMINI_OK))
        dispatched = client.post(
            "/v1/chat/completions",
            json={"model": FAST_MODEL, "messages": [{"role": "user", "content": "hello"}]},
        )
        assert dispatched.status_code == 200, dispatched.text

        quota_preview = _preview(client)
        assert quota_preview["selected"] == STRONG_MODEL
        assert _excluded_reasons(quota_preview) == {FAST_MODEL: "no_quota"}

        usage_before = client.get("/admin/v1/quotas", headers=AUTH).json()["models"]
        revision_before = client.get("/admin/v1/status", headers=AUTH).json()["revision"]
        audit_before = client.get("/admin/v1/audit", headers=AUTH).json()["total"]
        _preview(client)
        assert client.get("/admin/v1/quotas", headers=AUTH).json()["models"] == usage_before
        assert client.get("/admin/v1/status", headers=AUTH).json()["revision"] == revision_before
        assert client.get("/admin/v1/audit", headers=AUTH).json()["total"] == audit_before

        respx.post(STRONG_URL).mock(
            return_value=httpx.Response(
                429,
                headers={"retry-after": "30"},
                json={"error": {"message": "rate"}},
            )
        )
        limited = client.post(
            "/v1/chat/completions",
            json={"model": STRONG_MODEL, "messages": [{"role": "user", "content": "hello"}]},
        )
        assert limited.status_code == 429, limited.text

        cooldowns_before = client.get("/admin/v1/cooldowns", headers=AUTH).json()
        assert len(cooldowns_before["active_cooldowns"]) == 1
        cooling_preview = _preview(client)
        assert cooling_preview["selected"] is None
        assert _excluded_reasons(cooling_preview) == {
            FAST_MODEL: "no_quota",
            STRONG_MODEL: "cooling",
        }
        cooldowns_after = client.get("/admin/v1/cooldowns", headers=AUTH).json()
        assert len(cooldowns_after["active_cooldowns"]) == 1
        assert (
            cooldowns_after["active_cooldowns"][0]["remaining_seconds"]
            <= cooldowns_before["active_cooldowns"][0]["remaining_seconds"]
        )
        assert client.get("/admin/v1/status", headers=AUTH).json()["revision"] == revision_before


@respx.mock
def test_routing_preview_respects_context_breaker_and_validates_nested_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A context-length breaker excludes the model; validation rejects bad weights/shape."""
    _setup_preview_app(tmp_path, monkeypatch, name="preview-breaker")

    context_error = {
        "error": {
            "message": (
                "The input token count (50000) exceeds the maximum number of tokens allowed (1000)."
            )
        }
    }
    respx.post(FAST_URL).mock(return_value=httpx.Response(400, json=context_error))

    with TestClient(create_app()) as client:
        revision_before = client.get("/admin/v1/status", headers=AUTH).json()["revision"]
        audit_before = client.get("/admin/v1/audit", headers=AUTH).json()["total"]

        failed = client.post(
            "/v1/chat/completions",
            json={"model": FAST_MODEL, "messages": [{"role": "user", "content": "hello"}]},
        )
        assert failed.status_code == 400, failed.text
        breakers = client.get("/admin/v1/cooldowns", headers=AUTH).json()["active_breakers"]
        assert len(breakers) == 1
        assert breakers[0]["model_id"] == "fast-no-tools"

        large_context = _preview(
            client,
            {"requirements": {"input_tokens": 1000}},
        )
        assert large_context["selected"] == STRONG_MODEL
        reasons = _excluded_reasons(large_context)
        assert reasons == {FAST_MODEL: "no_quota"}
        assert "degraded" in large_context["excluded"][0]["detail"]

        # Above the published context window, capability filtering wins first.
        too_large = _preview(
            client,
            {"requirements": {"input_tokens": 50000}},
        )
        assert too_large["selected"] == STRONG_MODEL
        assert _excluded_reasons(too_large) == {FAST_MODEL: "context_window"}

        # Preview must be read-only with respect to the breaker, revision, and audit.
        assert len(client.get("/admin/v1/cooldowns", headers=AUTH).json()["active_breakers"]) == 1
        assert client.get("/admin/v1/status", headers=AUTH).json()["revision"] == revision_before
        assert client.get("/admin/v1/audit", headers=AUTH).json()["total"] == audit_before

        # Invalid total weight, nested unknown requirements, and negative tokens are 422s.
        for payload in (
            {"weights": {"quality": 0, "tool_support": 0, "latency": 0}},
            {"requirements": {"input_tokens": 10, "unknown_requirement": True}},
            {"requirements": {"input_tokens": -1}},
        ):
            bad = client.post("/admin/v1/routing/preview", headers=AUTH, json=payload)
            assert bad.status_code == 422, (payload, bad.text)
            assert bad.json()["error"]["code"] == "validation_error"
