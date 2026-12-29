"""Tests for template catalog registration, lifecycle, and health gating (T169, T170)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from free_router.api.main import create_app

AUTH = {"Authorization": "Bearer test-admin-token-1234"}


def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "m7.db"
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
      supports_tools: {value: false, provenance: published, source: "https://example.com"}
      supports_vision: {value: false, provenance: published, source: "https://example.com"}
      supports_json_schema: {value: false, provenance: published, source: "https://example.com"}
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_ADMIN_TOKEN", "test-admin-token-1234")
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "fake-google-key")
    monkeypatch.setenv("GROQ_KEY_PRIMARY", "fake-groq-key")
    return db_path


def _caps() -> dict[str, object]:
    return {
        "context_window": {
            "value": 8192,
            "provenance": "published",
            "source": "https://example.com",
        },
        "supports_streaming": {
            "value": True,
            "provenance": "published",
            "source": "https://example.com",
        },
        "supports_tools": {"value": False, "provenance": "assumed"},
        "supports_vision": {"value": False, "provenance": "assumed"},
        "supports_json_schema": {"value": False, "provenance": "assumed"},
    }


@respx.mock
def test_template_catalog_registration_and_health_gate_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_app(tmp_path, monkeypatch)

    with TestClient(create_app()) as client:
        # Catalog lists all 7 templates
        cat = client.get("/admin/v1/provider-templates", headers=AUTH)
        assert cat.status_code == 200
        names = {t["name"] for t in cat.json()["templates"]}
        assert {"google", "mistral", "groq", "cerebras", "sambanova", "openrouter", "zai"} <= names

        # Custom template is non-registrable (422)
        bad_custom = client.post(
            "/admin/v1/providers",
            headers={**AUTH, "If-Match": "0"},
            json={"template": "google"},
        )
        assert bad_custom.status_code == 422
        assert bad_custom.json()["error"]["code"] == "template_not_registrable"

        # Unknown template -> 404
        missing = client.post(
            "/admin/v1/providers",
            headers={**AUTH, "If-Match": "0"},
            json={"template": "does_not_exist"},
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "template_not_found"

        # Register groq (starts disabled, no models/keys created)
        reg = client.post(
            "/admin/v1/providers",
            headers={**AUTH, "If-Match": "0"},
            json={"template": "groq"},
        )
        assert reg.status_code == 200, reg.text
        body = reg.json()
        assert body["provider"] == "groq"
        assert body["enabled"] is False
        assert body["key_cap"] == 2
        assert body["models"] == []
        assert body["origin"] == "template"
        rev = body["revision"]

        # Enabling without passing health check -> 409 health_check_required
        blocked = client.put(
            "/admin/v1/providers/groq",
            headers={**AUTH, "If-Match": str(rev)},
            json={"enabled": True},
        )
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "health_check_required"

        # Add a model override for groq
        model_put = client.put(
            "/admin/v1/models/groq/llama-test",
            headers={**AUTH, "If-Match": str(rev)},
            json={
                "id": "groq/llama-test",
                "provider": "groq",
                "provider_id": "llama-test",
                "capabilities": _caps(),
            },
        )
        assert model_put.status_code == 200, model_put.text
        rev = model_put.json()["revision"]

        # Health check fails on 401 and skips downstream
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(401, json={"error": {"code": "invalid_api_key"}})
        )
        hc_fail = client.post(
            "/admin/v1/providers/groq/health-check",
            headers=AUTH,
            json={
                "model_id": "groq/llama-test",
                "check_completion": True,
                "check_streaming": True,
                "check_tools": True,
            },
        )
        assert hc_fail.status_code == 200
        assert hc_fail.json()["overall_status"] == "fail"
        assert hc_fail.json()["gating_eligible"] is False
        stages = {s["name"]: s["status"] for s in hc_fail.json()["stages"]}
        assert stages["unary_completion"] == "fail"
        assert stages["streaming"] == "skipped"
        assert stages["tool_calling"] == "skipped"

        # Health check passes -> enables groq
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                },
            )
        )
        hc_pass = client.post(
            "/admin/v1/providers/groq/health-check",
            headers=AUTH,
            json={"model_id": "groq/llama-test", "check_completion": True},
        )
        assert hc_pass.status_code == 200
        assert hc_pass.json()["overall_status"] == "pass"
        assert hc_pass.json()["gating_eligible"] is True

        enabled = client.put(
            "/admin/v1/providers/groq",
            headers={**AUTH, "If-Match": str(rev)},
            json={"enabled": True},
        )
        assert enabled.status_code == 200
        assert enabled.json()["enabled"] is True
        rev = enabled.json()["revision"]

        # Re-registering while enabled -> 409 provider_enabled
        rereg_blocked = client.post(
            "/admin/v1/providers",
            headers={**AUTH, "If-Match": str(rev)},
            json={"template": "groq"},
        )
        assert rereg_blocked.status_code == 409
        assert rereg_blocked.json()["error"]["code"] == "provider_enabled"

        # Provider delete endpoint does not exist (405)
        del_resp = client.delete("/admin/v1/providers/groq", headers=AUTH)
        assert del_resp.status_code == 405
