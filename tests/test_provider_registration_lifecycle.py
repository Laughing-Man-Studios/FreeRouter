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

        # Register groq (starts disabled, no models/keys created, single revision bump)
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
        assert body["revision"] == 1
        rev = body["revision"]

        # model_id: null with unknown key_alias -> 404 key_not_found
        bad_alias = client.post(
            "/admin/v1/providers/groq/health-check",
            headers=AUTH,
            json={"model_id": None, "key_alias": "nope", "check_completion": False},
        )
        assert bad_alias.status_code == 404
        assert bad_alias.json()["error"]["code"] == "key_not_found"

        # model_id: null with check_completion: false finds GROQ_KEY_PRIMARY env key
        no_model = client.post(
            "/admin/v1/providers/groq/health-check",
            headers=AUTH,
            json={"model_id": None, "check_completion": False},
        )
        assert no_model.status_code == 200, no_model.text
        assert no_model.json()["overall_status"] == "warn"
        assert no_model.json()["gating_eligible"] is False
        no_model_stages = {s["name"]: s["status"] for s in no_model.json()["stages"]}
        assert no_model_stages["template_valid"] == "pass"
        assert no_model_stages["credentials_present"] == "pass"

        # model_id: null with malformed GET /models fails with invalid_response
        respx.get("https://api.groq.com/openai/v1/models").mock(
            return_value=httpx.Response(200, json={"unexpected": []})
        )
        bad_models = client.post(
            "/admin/v1/providers/groq/health-check",
            headers=AUTH,
            json={"model_id": None, "check_completion": False, "check_models_list": True},
        )
        assert bad_models.status_code == 200
        assert bad_models.json()["overall_status"] == "fail"
        bad_models_stages = {s["name"]: s for s in bad_models.json()["stages"]}
        assert bad_models_stages["connectivity_models_list"]["status"] == "fail"
        assert bad_models_stages["connectivity_models_list"]["error_category"] == "invalid_response"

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

        # Malformed completion response (function: null) is classified as invalid_response
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [{"id": "1", "function": None}],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            )
        )
        hc_bad_shape = client.post(
            "/admin/v1/providers/groq/health-check",
            headers=AUTH,
            json={"model_id": "groq/llama-test", "check_completion": True},
        )
        assert hc_bad_shape.status_code == 200
        assert hc_bad_shape.json()["overall_status"] == "fail"
        bad_shape_stages = {s["name"]: s for s in hc_bad_shape.json()["stages"]}
        assert bad_shape_stages["unary_completion"]["error_category"] == "invalid_response"


@respx.mock
def test_health_check_pass_invalidation_and_disabled_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_app(tmp_path, monkeypatch)
    monkeypatch.setenv("ROUTER_KEY_RING_ACTIVE", "v1")
    monkeypatch.setenv("ROUTER_KEY_RING_V1", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")

    def _mock_ok() -> None:
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                    ]
                },
            )
        )

    def _pass_health_check(client: TestClient) -> None:
        _mock_ok()
        hc = client.post(
            "/admin/v1/providers/groq/health-check",
            headers=AUTH,
            json={"model_id": "groq/llama-test", "check_completion": True},
        )
        assert hc.status_code == 200
        assert hc.json()["gating_eligible"] is True

    def _assert_enable_blocked(client: TestClient, rev: int) -> None:
        blocked = client.put(
            "/admin/v1/providers/groq",
            headers={**AUTH, "If-Match": str(rev)},
            json={"enabled": True},
        )
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "health_check_required"

    with TestClient(create_app()) as client:
        reg = client.post(
            "/admin/v1/providers", headers={**AUTH, "If-Match": "0"}, json={"template": "groq"}
        )
        assert reg.status_code == 200
        rev = reg.json()["revision"]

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
        assert model_put.status_code == 200
        rev = model_put.json()["revision"]

        # Pass then re-register while disabled -> pass invalidated.
        _pass_health_check(client)
        rereg = client.post(
            "/admin/v1/providers",
            headers={**AUTH, "If-Match": str(rev)},
            json={"template": "groq"},
        )
        assert rereg.status_code == 200
        rev = rereg.json()["revision"]
        _assert_enable_blocked(client, rev)

        # Pass then create managed key -> pass invalidated.
        _pass_health_check(client)
        created = client.post(
            "/admin/v1/providers/groq/keys",
            headers={**AUTH, "If-Match": str(rev)},
            json={"alias": "primary", "api_key": "managed-secret-1", "enabled": True},
        )
        assert created.status_code == 200, created.text
        rev = created.json()["revision"]
        _assert_enable_blocked(client, rev)

        # Pass then rotate managed key -> pass invalidated.
        _pass_health_check(client)
        rotated = client.put(
            "/admin/v1/providers/groq/keys/primary",
            headers={**AUTH, "If-Match": str(rev)},
            json={"api_key": "managed-secret-2"},
        )
        assert rotated.status_code == 200
        rev = rotated.json()["revision"]
        _assert_enable_blocked(client, rev)

        # Pass then disable managed key -> pass invalidated and health check fails on disabled key.
        _pass_health_check(client)
        disabled_key = client.patch(
            "/admin/v1/providers/groq/keys/primary",
            headers={**AUTH, "If-Match": str(rev)},
            json={"enabled": False},
        )
        assert disabled_key.status_code == 200
        rev = disabled_key.json()["revision"]
        _assert_enable_blocked(client, rev)

        hc_disabled = client.post(
            "/admin/v1/providers/groq/health-check",
            headers=AUTH,
            json={"model_id": None, "key_alias": "primary", "check_completion": False},
        )
        assert hc_disabled.status_code == 200
        disabled_stages = {s["name"]: s for s in hc_disabled.json()["stages"]}
        assert disabled_stages["credentials_present"]["status"] == "fail"
        assert disabled_stages["credentials_present"]["error_category"] == "ManagedKeyDisabledError"

        # Re-enable key, pass, then delete key -> pass invalidated.
        reenabled = client.patch(
            "/admin/v1/providers/groq/keys/primary",
            headers={**AUTH, "If-Match": str(rev)},
            json={"enabled": True},
        )
        assert reenabled.status_code == 200
        rev = reenabled.json()["revision"]
        _pass_health_check(client)
        deleted = client.delete(
            "/admin/v1/providers/groq/keys/primary",
            headers={**AUTH, "If-Match": str(rev)},
        )
        assert deleted.status_code == 200
        rev = deleted.json()["revision"]
        _assert_enable_blocked(client, rev)
