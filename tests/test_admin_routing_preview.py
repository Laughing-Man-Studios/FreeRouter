"""Tests for server-side POST /admin/v1/routing/preview."""

from __future__ import annotations

from pathlib import Path

import pytest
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
