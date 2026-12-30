"""Admin API mutations, snapshots, concurrency and audit tests (Issue #29, T124-T127)."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from conftest import capabilities_yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from free_router.api.main import create_app
from free_router.core.admin_auth import ADMIN_TOKEN_ENV
from free_router.providers.google.adapter import GOOGLE_API_BASE
from free_router.storage.errors import StorageUnavailableError
from free_router.storage.models import AuditEventInput, AuditOutcome
from free_router.storage.sqlite import SqliteAuditRepository

ADMIN_TOKEN = "admin-token-mutation-sentinel-7c2e"
AUTH = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
MODEL = "google/gemini-3.5-flash-lite"
PROVIDER_MODEL_ID = "gemini-3.5-flash-lite"
GENERATE_URL = f"{GOOGLE_API_BASE}/v1beta/models/{PROVIDER_MODEL_ID}:generateContent"
PRO_MODEL = "google/gemini-3.5-pro"
PRO_PROVIDER_MODEL_ID = "gemini-3.5-pro"
PRO_GENERATE_URL = f"{GOOGLE_API_BASE}/v1beta/models/{PRO_PROVIDER_MODEL_ID}:generateContent"
ENV_KEY = "test-google-key-primary"
MANAGED_SECRET = "managed-secret-sentinel-a1b2c3"
ROTATED_SECRET = "rotated-secret-sentinel-d4e5f6"


def _b64_key(byte_val: int = 1) -> str:
    return base64.b64encode(bytes([byte_val]) * 32).decode("ascii")


def _gemini_ok(text: str = "ok") -> dict[str, object]:
    return {
        "candidates": [
            {
                "content": {"parts": [{"text": text}], "role": "model"},
                "finishReason": "STOP",
                "index": 0,
            }
        ]
    }


TWO_MODEL_CONFIG = (
    "routing:\n"
    "  weights:\n"
    "    quality: 1.0\n"
    "    tool_support: 0.0\n"
    "    latency: 0.0\n"
    "  latency_ceiling_ms: 5000\n"
    "models:\n"
    '  - id: "google/gemini-3.5-flash-lite"\n'
    '    provider: "google"\n'
    '    provider_id: "gemini-3.5-flash-lite"\n'
    "    routing:\n"
    "      quality: 50\n"
    "      latency_ms: 1000\n" + capabilities_yaml() + '  - id: "google/gemini-3.5-pro"\n'
    '    provider: "google"\n'
    '    provider_id: "gemini-3.5-pro"\n'
    "    routing:\n"
    "      quality: 90\n"
    "      latency_ms: 4500\n" + capabilities_yaml()
)


@pytest.fixture
def mut_app(
    workdir: Path,
    tmp_path: Path,
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[Callable[[], FastAPI], Path]]:
    """Factory for an authenticated app on a persistent throwaway database."""
    write_config()
    set_api_key()
    db_path = tmp_path / "router.db"
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv(ADMIN_TOKEN_ENV, ADMIN_TOKEN)
    monkeypatch.setenv("ROUTER_KEY_RING_ACTIVE", "v1")
    monkeypatch.setenv("ROUTER_KEY_RING_V1", _b64_key(1))
    yield create_app, db_path


@pytest.fixture
def two_model_app(
    workdir: Path,
    tmp_path: Path,
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[Callable[[], FastAPI], Path]]:
    """Factory for an authenticated app declaring two routed models."""
    write_config(TWO_MODEL_CONFIG)
    set_api_key()
    db_path = tmp_path / "router.db"
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv(ADMIN_TOKEN_ENV, ADMIN_TOKEN)
    monkeypatch.setenv("ROUTER_KEY_RING_ACTIVE", "v1")
    monkeypatch.setenv("ROUTER_KEY_RING_V1", _b64_key(1))
    yield create_app, db_path


def _revision(client: TestClient) -> int:
    return int(client.get("/admin/v1/providers", headers=AUTH).json()["revision"])


def _admin(
    client: TestClient,
    method: str,
    path: str,
    *,
    revision: int | None = None,
    **kwargs: Any,
) -> httpx.Response:
    headers = dict(AUTH)
    headers.update(kwargs.pop("headers", {}))
    if revision is not None:
        headers["If-Match"] = str(revision)
    return client.request(method, path, headers=headers, **kwargs)


def _audit_items(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    response = client.get("/admin/v1/audit", params=params, headers=AUTH)
    assert response.status_code == 200
    items: list[dict[str, Any]] = response.json()["items"]
    return items


def _audit_json(client: TestClient) -> str:
    response = client.get("/admin/v1/audit", params={"limit": 500}, headers=AUTH)
    assert response.status_code == 200
    return response.text


def _assert_closed_audit_shape(items: list[dict[str, Any]]) -> None:
    expected = {
        "id",
        "occurred_at",
        "actor",
        "action",
        "resource_type",
        "resource_id",
        "outcome",
        "correlation_id",
        "revision",
        "changed_fields",
        "key_version_id",
        "reason_code",
    }
    for item in items:
        assert set(item) == expected
        assert isinstance(item["actor"], str)
        assert isinstance(item["action"], str)
        assert isinstance(item["resource_type"], str)
        assert isinstance(item["resource_id"], str)
        assert item["outcome"] in {"success", "rejected", "failed", "error"}
        assert isinstance(item["correlation_id"], str)


def _dispatch(
    client: TestClient,
    *,
    model: str = MODEL,
    stream: bool = False,
) -> httpx.Response:
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "hello"}],
    }
    if stream:
        body["stream"] = True
    return client.post("/v1/chat/completions", json=body)


# ---------------------------------------------------------------------------
# T124/T125: provider-key lifecycle, precedence and secret privacy
# ---------------------------------------------------------------------------


@respx.mock
def test_provider_key_lifecycle_rotates_revision_and_never_leaks(
    mut_app: tuple[Callable[[], FastAPI], Path],
    json_logs: Any,
) -> None:
    factory, db_path = mut_app
    secret_fragment = MANAGED_SECRET[-12:]
    rotated_fragment = ROTATED_SECRET[-12:]
    generate = respx.post(GENERATE_URL).mock(return_value=httpx.Response(200, json=_gemini_ok()))

    with TestClient(factory()) as client:
        assert _revision(client) == 0

        created = _admin(
            client,
            "POST",
            "/admin/v1/providers/google/keys",
            revision=0,
            json={"alias": "primary", "api_key": MANAGED_SECRET},
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["source"] == "managed_overriding_env"
        assert body["revision"] == 1
        assert body["key_version_id"] == "v1"
        assert body["enabled"] is True
        assert MANAGED_SECRET not in created.text
        assert secret_fragment not in created.text
        assert _revision(client) == 1

        listed = _admin(client, "GET", "/admin/v1/providers/google/keys")
        assert listed.status_code == 200
        assert MANAGED_SECRET not in listed.text
        assert secret_fragment not in listed.text
        single = _admin(client, "GET", "/admin/v1/providers/google/keys/primary")
        assert single.status_code == 200
        assert "api_key" not in single.json()
        assert "ciphertext" not in single.text
        assert MANAGED_SECRET not in single.text

        # Managed record overrides the environment key on dispatch.
        assert _dispatch(client).status_code == 200
        assert generate.calls[-1].request.headers["x-goog-api-key"] == MANAGED_SECRET

        # Rotate secret and disable in one mutation; one revision bump.
        rotated = _admin(
            client,
            "PUT",
            "/admin/v1/providers/google/keys/primary",
            revision=1,
            json={"api_key": ROTATED_SECRET, "enabled": False},
        )
        assert rotated.status_code == 200, rotated.text
        assert rotated.json()["enabled"] is False
        assert rotated.json()["revision"] == 2
        assert ROTATED_SECRET not in rotated.text
        assert rotated_fragment not in rotated.text
        assert _revision(client) == 2

        # Disabled managed key refuses dispatch and never falls back to env.
        calls_before = generate.call_count
        disabled_dispatch = _dispatch(client)
        assert disabled_dispatch.status_code == 503
        assert generate.call_count == calls_before

        enabled = _admin(
            client,
            "PATCH",
            "/admin/v1/providers/google/keys/primary",
            revision=2,
            json={"enabled": True},
        )
        assert enabled.status_code == 200
        assert enabled.json()["revision"] == 3
        assert enabled.json()["key_version_id"] == "v1"

        assert _dispatch(client).status_code == 200
        assert generate.calls[-1].request.headers["x-goog-api-key"] == ROTATED_SECRET

        ring = _admin(client, "GET", "/admin/v1/key-ring")
        assert ring.status_code == 200
        assert ring.json()["version_counts"]["v1"] == 1

        deleted = _admin(client, "DELETE", "/admin/v1/providers/google/keys/primary", revision=3)
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] is True
        assert deleted.json()["env_key_restored"] is True
        assert deleted.json()["revision"] == 4

        # Deleting the override restores the environment key.
        assert _dispatch(client).status_code == 200
        assert generate.calls[-1].request.headers["x-goog-api-key"] == ENV_KEY

        # Every key version of every secret is absent from responses, audit and logs.
        audit_text = _audit_json(client)
        items = _audit_items(client)
        _assert_closed_audit_shape(items)
        for action in ("key.create", "key.rotate_secret", "key.enable", "key.delete"):
            matching = [item for item in items if item["action"] == action]
            assert len(matching) == 1, action
            assert matching[0]["outcome"] == "success"
            assert matching[0]["key_version_id"] == "v1"

        for sentinel in (MANAGED_SECRET, ROTATED_SECRET, secret_fragment, rotated_fragment):
            assert sentinel not in audit_text
            assert sentinel not in json.dumps(items)

        # Raw database tables contain ciphertext but neither plaintext nor fragment.
        connection = sqlite3.connect(db_path)
        try:
            envelopes = connection.execute(
                "select nonce, ciphertext from provider_key_envelopes"
            ).fetchall()
            assert envelopes == []  # deleted row is gone
            managed_rows = connection.execute("select value from managed_configs").fetchall()
            audit_rows = connection.execute("select * from audit_events").fetchall()
        finally:
            connection.close()
        db_blob = repr(managed_rows) + repr(audit_rows)
        for sentinel in (
            MANAGED_SECRET,
            ROTATED_SECRET,
            secret_fragment,
            rotated_fragment,
        ):
            assert sentinel not in db_blob
            assert sentinel not in "\n".join(json_logs.lines)

    # Re-create a key and inspect at-rest ciphertext: plaintext never appears.
    with TestClient(factory()) as client:
        created = _admin(
            client,
            "POST",
            "/admin/v1/providers/google/keys",
            revision=4,
            json={"alias": "primary", "api_key": MANAGED_SECRET},
        )
        assert created.status_code == 200
        assert created.json()["revision"] == 5

    raw_db = db_path.read_bytes()
    assert MANAGED_SECRET.encode() not in raw_db
    assert secret_fragment.encode() not in raw_db
    connection = sqlite3.connect(db_path)
    try:
        row = connection.execute(
            "select nonce, ciphertext, key_version_id from provider_key_envelopes"
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    assert isinstance(row[0], bytes) and isinstance(row[1], bytes)
    assert row[2] == "v1"


def test_deleting_sole_key_without_env_key_returns_409_and_keeps_snapshot(
    mut_app: tuple[Callable[[], FastAPI], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, _ = mut_app
    with TestClient(factory()) as client:
        created = _admin(
            client,
            "POST",
            "/admin/v1/providers/google/keys",
            revision=0,
            json={"alias": "primary", "api_key": MANAGED_SECRET},
        )
        assert created.status_code == 200
        monkeypatch.delenv("GOOGLE_KEY_PRIMARY", raising=False)
        rejected = _admin(client, "DELETE", "/admin/v1/providers/google/keys/primary", revision=1)
        assert rejected.status_code == 409
        assert rejected.json()["error"]["code"] == "credential_in_use"
        assert _revision(client) == 1
        assert MANAGED_SECRET not in rejected.text
        keys = _admin(client, "GET", "/admin/v1/providers/google/keys").json()["keys"]
        assert keys[0]["source"] == "managed"

        rejects = _audit_items(client, outcome="rejected")
        assert rejects[0]["action"] == "key.delete"
        assert rejects[0]["reason_code"] == "credential_in_use"
        _assert_closed_audit_shape(rejects)


def test_key_cap_rejects_third_google_alias_and_audits(
    mut_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = mut_app
    with TestClient(factory()) as client:
        secondary = _admin(
            client,
            "POST",
            "/admin/v1/providers/google/keys",
            revision=0,
            json={"alias": "secondary", "api_key": "secondary-secret"},
        )
        assert secondary.status_code == 200
        third = _admin(
            client,
            "POST",
            "/admin/v1/providers/google/keys",
            revision=1,
            json={"alias": "tertiary", "api_key": "tertiary-secret"},
        )
        assert third.status_code == 422
        assert third.json()["error"]["code"] == "validation_error"
        assert _revision(client) == 1
        rejects = _audit_items(client, outcome="rejected")
        assert len(rejects) == 1
        assert rejects[0]["reason_code"] == "key_cap_exceeded"


def test_same_alias_under_two_providers_is_independent(
    mut_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = mut_app
    with TestClient(factory()) as client:
        google = _admin(
            client,
            "POST",
            "/admin/v1/providers/google/keys",
            revision=0,
            json={"alias": "primary", "api_key": "google-managed"},
        )
        assert google.status_code == 200
        mistral = _admin(
            client,
            "POST",
            "/admin/v1/providers/mistral/keys",
            revision=1,
            json={"alias": "primary", "api_key": "mistral-managed"},
        )
        assert mistral.status_code == 200
        assert mistral.json()["provider"] == "mistral"

        deleted = _admin(client, "DELETE", "/admin/v1/providers/google/keys/primary", revision=2)
        assert deleted.status_code == 200
        google_keys = _admin(client, "GET", "/admin/v1/providers/google/keys").json()["keys"]
        mistral_keys = _admin(client, "GET", "/admin/v1/providers/mistral/keys").json()["keys"]
        assert google_keys[0]["alias"] == "primary"
        assert mistral_keys[0]["alias"] == "primary"
        assert mistral_keys[0]["source"] == "managed"
        assert mistral_keys[0]["revision"] == 2


def test_key_ring_rotation_reencrypts_and_advances_revision_once(
    mut_app: tuple[Callable[[], FastAPI], Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    factory, db_path = mut_app
    with TestClient(factory()) as client:
        created = _admin(
            client,
            "POST",
            "/admin/v1/providers/google/keys",
            revision=0,
            json={"alias": "primary", "api_key": MANAGED_SECRET},
        )
        assert created.status_code == 200
        assert _revision(client) == 1

        # Zero-target rotation is a no-op for revision but still audited.
        noop = _admin(client, "POST", "/admin/v1/key-ring/rotate", revision=1, json={})
        assert noop.status_code == 200, noop.text
        assert noop.json()["rotated_count"] == 0
        assert noop.json()["new_revision"] == 1
        assert _revision(client) == 1

    # Configure v2 as active while retaining v1 for decrypt/inspection.
    monkeypatch.setenv("ROUTER_KEY_RING_ACTIVE", "v2")
    monkeypatch.setenv("ROUTER_KEY_RING_V2", _b64_key(2))
    with TestClient(factory()) as client:
        rotated = _admin(client, "POST", "/admin/v1/key-ring/rotate", revision=1, json={})
        assert rotated.status_code == 200, rotated.text
        body = rotated.json()
        assert body["active_version_id"] == "v2"
        assert body["rotated_count"] == 1
        assert body["new_revision"] == 2
        assert body["rotated_keys"] == [["google", "primary"]]
        assert MANAGED_SECRET not in rotated.text

        keys = _admin(client, "GET", "/admin/v1/providers/google/keys").json()["keys"]
        assert keys[0]["key_version_id"] == "v2"
        ring = _admin(client, "GET", "/admin/v1/key-ring").json()
        assert ring["version_counts"]["v1"] == 0
        assert ring["version_counts"]["v2"] == 1
        assert "v1" in ring["retirable_versions"]


@respx.mock
def test_dispatch_decrypt_failure_is_audited_without_secret_content(
    mut_app: tuple[Callable[[], FastAPI], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, _ = mut_app
    with TestClient(factory()) as client:
        created = _admin(
            client,
            "POST",
            "/admin/v1/providers/google/keys",
            revision=0,
            json={"alias": "primary", "api_key": MANAGED_SECRET},
        )
        assert created.status_code == 200

    # Re-open with the same version id but different master material. Startup
    # accepts the configured version; dispatch decryption fails and is audited.
    monkeypatch.setenv("ROUTER_KEY_RING_V1", _b64_key(9))
    route = respx.post(GENERATE_URL).mock(return_value=httpx.Response(200, json=_gemini_ok()))
    with TestClient(factory()) as client:
        response = _dispatch(client)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "credential_unavailable"
        assert not route.called
        assert MANAGED_SECRET not in response.text
        audit = client.get("/admin/v1/audit", params={"action": "key.decrypt_failed"}, headers=AUTH)
        assert audit.status_code == 200
        items = audit.json()["items"]
        assert len(items) == 1
        item = items[0]
        assert item["actor"] == "system"
        assert item["resource_type"] == "provider_key"
        assert item["resource_id"] == "google/primary"
        assert item["outcome"] == "error"
        assert item["key_version_id"] == "v1"
        assert item["reason_code"] == "key_crypto_error"
        assert MANAGED_SECRET not in audit.text
        _assert_closed_audit_shape(items)


# ---------------------------------------------------------------------------
# T124/T125: provider, model and capability mutations
# ---------------------------------------------------------------------------


@respx.mock
def test_provider_disable_and_enable_apply_immediately_to_models_and_dispatch(
    mut_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = mut_app
    route = respx.post(GENERATE_URL).mock(return_value=httpx.Response(200, json=_gemini_ok()))
    with TestClient(factory()) as client:
        disabled = _admin(
            client,
            "PUT",
            "/admin/v1/providers/google",
            revision=0,
            json={"enabled": False},
        )
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["enabled"] is False
        assert disabled.json()["revision"] == 1

        models = client.get("/v1/models").json()["data"]
        assert next(m for m in models if m["id"] == MODEL)["available"] is False
        assert next(m for m in models if m["id"] == "free")["available"] is False
        refused = _dispatch(client)
        assert refused.status_code == 503
        assert not route.called

        hc = _admin(
            client,
            "POST",
            "/admin/v1/providers/google/health-check",
            revision=1,
            json={"model_id": MODEL, "check_completion": True},
        )
        assert hc.status_code == 200, hc.text
        assert hc.json()["overall_status"] == "pass"
        assert hc.json()["gating_eligible"] is True

        enabled = _admin(
            client,
            "PUT",
            "/admin/v1/providers/google",
            revision=1,
            json={"enabled": True},
        )
        assert enabled.status_code == 200
        assert enabled.json()["enabled"] is True
        assert _dispatch(client).status_code == 200
        assert route.called


@respx.mock
def test_model_crud_and_capability_provenance_validation(
    mut_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = mut_app
    pro_route = respx.post(PRO_GENERATE_URL).mock(
        return_value=httpx.Response(200, json=_gemini_ok("from pro"))
    )
    with TestClient(factory()) as client:
        pro_model = {
            "id": PRO_MODEL,
            "provider": "google",
            "provider_id": PRO_PROVIDER_MODEL_ID,
            "capabilities": {
                "context_window": {
                    "value": 1000000,
                    "provenance": "published",
                    "source": "https://example.test/docs",
                },
                "supports_streaming": {
                    "value": True,
                    "provenance": "measured",
                    "source": "test measurement 2026-11-04",
                },
                "supports_tools": {"value": False, "provenance": "assumed"},
                "supports_vision": {"value": False, "provenance": "assumed"},
                "supports_json_schema": {"value": False, "provenance": "assumed"},
            },
            "fallback_models": [],
            "cooldown_seconds": 60,
            "quota": [],
            "key_aliases": ["primary"],
        }
        created = _admin(
            client,
            "PUT",
            f"/admin/v1/models/{PRO_MODEL}",
            revision=0,
            json=pro_model,
        )
        assert created.status_code == 200, created.text
        assert created.json()["managed"] is True
        assert created.json()["revision"] == 1
        assert _dispatch(client, model=PRO_MODEL).status_code == 200
        assert pro_route.called

        # Exact model routing is preserved: a flash request still goes to flash.
        assert MODEL in [m["id"] for m in client.get("/v1/models").json()["data"]]

        # Valid capability update.
        good_caps = {
            "context_window": {
                "value": 2000000,
                "provenance": "published",
                "source": "updated docs",
            },
            "supports_streaming": {
                "value": True,
                "provenance": "measured",
                "source": "updated measurement",
            },
            "supports_tools": {"value": False, "provenance": "assumed"},
            "supports_vision": {"value": False, "provenance": "assumed"},
            "supports_json_schema": {"value": False, "provenance": "assumed"},
        }
        updated = _admin(
            client,
            "PUT",
            f"/admin/v1/models/{PRO_MODEL}/capabilities",
            revision=1,
            json={"capabilities": good_caps},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["capabilities"]["context_window"]["value"] == 2000000
        assert updated.json()["revision"] == 2
        revision_before_rejects = 2

        # Missing source for measured/published, and source present for assumed.
        sentinel = "rejected-capability-sentinel-91e"
        invalid_missing = json.loads(json.dumps(good_caps))
        del invalid_missing["supports_streaming"]["source"]
        invalid_missing["supports_streaming"]["source"] = None
        missing = _admin(
            client,
            "PUT",
            f"/admin/v1/models/{PRO_MODEL}/capabilities",
            revision=revision_before_rejects,
            json={"capabilities": invalid_missing},
        )
        assert missing.status_code == 422
        assert missing.json()["error"]["code"] == "validation_error"
        assert sentinel not in missing.text

        invalid_assumed = json.loads(json.dumps(good_caps))
        invalid_assumed["supports_tools"] = {
            "value": False,
            "provenance": "assumed",
            "source": sentinel,
        }
        assumed = _admin(
            client,
            "PUT",
            f"/admin/v1/models/{PRO_MODEL}/capabilities",
            revision=revision_before_rejects,
            json={"capabilities": invalid_assumed},
        )
        assert assumed.status_code == 422
        assert sentinel not in assumed.text
        assert _revision(client) == revision_before_rejects
        assert (
            _admin(client, "GET", f"/admin/v1/models/{PRO_MODEL}").json()["capabilities"][
                "context_window"
            ]["value"]
            == 2000000
        )

        # Superseded capability mutations are rejected and audited.
        rejects = _audit_items(client, outcome="rejected")
        assert len(rejects) >= 2
        _assert_closed_audit_shape(rejects)
        assert sentinel not in _audit_json(client)

        # Delete the managed-only model: it disappears from configuration.
        deleted = _admin(client, "DELETE", f"/admin/v1/models/{PRO_MODEL}", revision=2)
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["restored_from_base"] is False
        assert _admin(client, "GET", f"/admin/v1/models/{PRO_MODEL}").status_code == 404


def test_model_validation_errors_do_not_echo_payload_secrets(
    mut_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = mut_app
    sentinel = "model-body-secret-sentinel-73d1"
    with TestClient(factory()) as client:
        response = _admin(
            client,
            "PUT",
            f"/admin/v1/models/{MODEL}",
            revision=0,
            json={
                "id": MODEL,
                "provider": "google",
                "provider_id": MODEL,
                "capabilities": {"context_window": {"value": sentinel}},
                "unexpected": sentinel,
            },
        )
        assert response.status_code == 422
        assert sentinel not in response.text
        assert _revision(client) == 0
        rejects = _audit_items(client, outcome="rejected")
        assert len(rejects) == 1
        assert rejects[0]["reason_code"] == "validation_error"


# ---------------------------------------------------------------------------
# T124/T125: quotas, cooldowns and routing
# ---------------------------------------------------------------------------


@respx.mock
def test_quota_and_cooldown_policies_apply_immediately_and_preserve_state(
    mut_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = mut_app
    route = respx.post(GENERATE_URL)
    route.side_effect = [
        httpx.Response(429, headers={"retry-after": "30"}, json={"error": {"message": "rate"}}),
        httpx.Response(200, json=_gemini_ok()),
    ]
    with TestClient(factory()) as client:
        quota = _admin(
            client,
            "PUT",
            "/admin/v1/quotas",
            revision=0,
            json={"estimation_safety_margin": 1.5, "output_token_assumption": 800},
        )
        assert quota.status_code == 200, quota.text
        assert quota.json()["revision"] == 1
        assert quota.json()["policy"]["estimation_safety_margin"] == 1.5

        model_quota = _admin(
            client,
            "PUT",
            f"/admin/v1/quotas/models/{MODEL}",
            revision=1,
            json={
                "quota": [
                    {
                        "resource": "requests",
                        "limit": 5,
                        "window_seconds": 60,
                        "provenance": "measured",
                    }
                ]
            },
        )
        assert model_quota.status_code == 200, model_quota.text
        assert model_quota.json()["revision"] == 2

        cooldown_policy = _admin(
            client,
            "PUT",
            "/admin/v1/cooldowns",
            revision=2,
            json={"max_cooldown_seconds": 60},
        )
        assert cooldown_policy.status_code == 200
        assert cooldown_policy.json()["max_cooldown_seconds"] == 60
        model_cooldown = _admin(
            client,
            "PUT",
            f"/admin/v1/cooldowns/models/{MODEL}",
            revision=3,
            json={"cooldown_seconds": 12.5},
        )
        assert model_cooldown.status_code == 200
        assert _revision(client) == 4

        # Invalid quantitative policies do not change state and are audited.
        for path, payload in (
            ("/admin/v1/quotas", {"estimation_safety_margin": 1.0, "output_token_assumption": 1}),
            ("/admin/v1/cooldowns", {"max_cooldown_seconds": 0}),
            (f"/admin/v1/cooldowns/models/{MODEL}", {"cooldown_seconds": 0}),
            (
                f"/admin/v1/quotas/models/{MODEL}",
                {
                    "quota": [
                        {
                            "resource": "requests",
                            "limit": -1,
                            "window_seconds": 60,
                            "provenance": "measured",
                        }
                    ]
                },
            ),
        ):
            bad = _admin(client, "PUT", path, revision=4, json=payload)
            assert bad.status_code == 422, (path, bad.text)
        assert _revision(client) == 4

        # A real rate limit produces an active cooldown and persisted state.
        limited = _dispatch(client)
        assert limited.status_code == 429
        cooldowns = _admin(client, "GET", "/admin/v1/cooldowns").json()
        assert cooldowns["max_cooldown_seconds"] == 60
        assert cooldowns["models"][0]["cooldown_seconds"] == 12.5
        assert len(cooldowns["active_cooldowns"]) == 1
        assert cooldowns["active_cooldowns"][0]["model_id"] == PROVIDER_MODEL_ID

        # Reconfiguring quota limits keeps live usage entries rather than resetting.
        usage_before = _admin(client, "GET", "/admin/v1/quotas").json()["models"][0]["usage"]
        assert usage_before
        updated = _admin(
            client,
            "PUT",
            f"/admin/v1/quotas/models/{MODEL}",
            revision=4,
            json={
                "quota": [
                    {
                        "resource": "requests",
                        "limit": 10,
                        "window_seconds": 60,
                        "provenance": "measured",
                    }
                ]
            },
        )
        assert updated.status_code == 200
        usage_after = _admin(client, "GET", "/admin/v1/quotas").json()["models"][0]["usage"]
        assert usage_after[0]["limit"] == 10
        assert usage_after[0]["used"] == usage_before[0]["used"]

        cleared = _admin(
            client,
            "DELETE",
            f"/admin/v1/cooldowns/active/google/{PROVIDER_MODEL_ID}",
            revision=5,
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["cleared"] is True
        assert _revision(client) == 6
        assert _admin(client, "GET", "/admin/v1/cooldowns").json()["active_cooldowns"] == []
        assert _dispatch(client).status_code == 200


@respx.mock
def test_routing_weights_and_fallback_mutations_validate_and_apply(
    mut_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = mut_app
    respx.post(GENERATE_URL).mock(return_value=httpx.Response(200, json=_gemini_ok()))
    with TestClient(factory()) as client:
        for bad_weights in (
            {"quality": 0, "tool_support": 0, "latency": 0},
            {"quality": 1, "quota": 1},
            {"quality": 1, "reliability": 1},
        ):
            bad = _admin(
                client,
                "PUT",
                "/admin/v1/routing/weights",
                revision=0,
                json={"weights": bad_weights},
            )
            assert bad.status_code == 422, (bad_weights, bad.text)

        updated = _admin(
            client,
            "PUT",
            "/admin/v1/routing/weights",
            revision=0,
            json={
                "weights": {"quality": 0.5, "tool_support": 0.2, "latency": 0.3},
                "latency_ceiling_ms": 4000,
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["revision"] == 1
        assert updated.json()["latency_ceiling_ms"] == 4000
        readback = _admin(client, "GET", "/admin/v1/routing/weights").json()
        assert readback["weights"] == {"quality": 0.5, "tool_support": 0.2, "latency": 0.3}

        # Unknown target and self-reference fallbacks are rejected.
        for fallback_map in (
            {MODEL: ["google/unknown"]},
            {MODEL: [MODEL]},
            {"google/unknown": []},
        ):
            bad = _admin(
                client,
                "PUT",
                "/admin/v1/routing/fallbacks",
                revision=1,
                json={"fallbacks": fallback_map},
            )
            assert bad.status_code in (404, 422), (fallback_map, bad.text)

        empty = _admin(
            client, "PUT", "/admin/v1/routing/fallbacks", revision=1, json={"fallbacks": {}}
        )
        assert empty.status_code == 422


@respx.mock
async def test_routing_fallback_single_hop_and_exact_model_invariants(
    workdir: Path,
    tmp_path: Path,
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_config()
    set_api_key()
    monkeypatch.setenv("ROUTER_DB_PATH", str(tmp_path / "router.db"))
    monkeypatch.setenv(ADMIN_TOKEN_ENV, ADMIN_TOKEN)
    monkeypatch.setenv("ROUTER_KEY_RING_ACTIVE", "v1")
    monkeypatch.setenv("ROUTER_KEY_RING_V1", _b64_key(1))

    flash = respx.post(GENERATE_URL).mock(
        return_value=httpx.Response(200, json=_gemini_ok("flash"))
    )
    pro = respx.post(PRO_GENERATE_URL).mock(
        return_value=httpx.Response(200, json=_gemini_ok("pro"))
    )
    app = create_app()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            pro_model = {
                "id": PRO_MODEL,
                "provider": "google",
                "provider_id": PRO_PROVIDER_MODEL_ID,
                "capabilities": {
                    "context_window": {
                        "value": 1000000,
                        "provenance": "published",
                        "source": "https://example.test/docs",
                    },
                    "supports_streaming": {
                        "value": True,
                        "provenance": "measured",
                        "source": "test",
                    },
                    "supports_tools": {"value": False, "provenance": "assumed"},
                    "supports_vision": {"value": False, "provenance": "assumed"},
                    "supports_json_schema": {"value": False, "provenance": "assumed"},
                },
                "fallback_models": [],
                "cooldown_seconds": 60,
                "quota": [],
                "key_aliases": ["primary"],
            }
            created = await client.put(
                f"/admin/v1/models/{PRO_MODEL}",
                headers={**AUTH, "If-Match": "0"},
                json=pro_model,
            )
            assert created.status_code == 200, created.text
            allowed = await client.put(
                "/admin/v1/routing/fallbacks",
                headers={**AUTH, "If-Match": "1"},
                json={"fallbacks": {MODEL: [PRO_MODEL]}},
            )
            assert allowed.status_code == 200, allowed.text
            assert allowed.json()["fallbacks"][MODEL] == [PRO_MODEL]
            assert allowed.json()["revision"] == 2

            chain = await client.put(
                "/admin/v1/routing/fallbacks",
                headers={**AUTH, "If-Match": "2"},
                json={"fallbacks": {PRO_MODEL: [MODEL]}},
            )
            assert chain.status_code == 422
            assert (await client.get("/admin/v1/providers", headers=AUTH)).json()["revision"] == 2

            # Exact-model requests never cross-model fallback.
            explicit = await client.post(
                "/v1/chat/completions",
                json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
            )
            assert explicit.status_code == 200
            assert explicit.json()["model"] == MODEL
            assert flash.call_count == 1
            assert pro.call_count == 0


# ---------------------------------------------------------------------------
# T125: optimistic concurrency and stale-revision atomicity
# ---------------------------------------------------------------------------


def test_stale_revision_returns_409_across_all_mutation_classes(
    mut_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = mut_app
    with TestClient(factory()) as client:
        create = _admin(
            client,
            "POST",
            "/admin/v1/providers/google/keys",
            revision=0,
            json={"alias": "primary", "api_key": MANAGED_SECRET},
        )
        assert create.status_code == 200
        assert _revision(client) == 1

        model_body = _admin(client, "GET", f"/admin/v1/models/{MODEL}").json()
        # ModelAdminResponse is accepted by ModelUpsertRequest except for
        # server-owned fields, which we strip here.
        model_payload = {
            key: model_body[key]
            for key in (
                "id",
                "provider",
                "provider_id",
                "capabilities",
                "routing",
                "fallback_models",
                "cooldown_seconds",
                "quota",
                "key_aliases",
            )
        }
        caps = model_body["capabilities"]

        stale_cases: list[tuple[str, str, dict[str, Any] | None]] = [
            ("PUT", "/admin/v1/providers/google", {"enabled": False}),
            (
                "POST",
                "/admin/v1/providers/google/keys",
                {"alias": "secondary", "api_key": "secondary-secret"},
            ),
            (
                "PUT",
                "/admin/v1/providers/google/keys/primary",
                {"api_key": ROTATED_SECRET},
            ),
            (
                "PATCH",
                "/admin/v1/providers/google/keys/primary",
                {"enabled": False},
            ),
            ("DELETE", "/admin/v1/providers/google/keys/primary", None),
            ("POST", "/admin/v1/key-ring/rotate", {}),
            ("PUT", f"/admin/v1/models/{MODEL}", model_body_to_payload(model_payload)),
            (
                "PUT",
                f"/admin/v1/models/{MODEL}/capabilities",
                {"capabilities": caps},
            ),
            (
                "PUT",
                "/admin/v1/quotas",
                {"estimation_safety_margin": 1.4, "output_token_assumption": 900},
            ),
            (
                "PUT",
                f"/admin/v1/quotas/models/{MODEL}",
                {
                    "quota": [
                        {
                            "resource": "requests",
                            "limit": 4,
                            "window_seconds": 60,
                            "provenance": "measured",
                        }
                    ]
                },
            ),
            ("PUT", "/admin/v1/cooldowns", {"max_cooldown_seconds": 30}),
            (
                "PUT",
                f"/admin/v1/cooldowns/models/{MODEL}",
                {"cooldown_seconds": 5},
            ),
            (
                "DELETE",
                f"/admin/v1/cooldowns/active/google/{PROVIDER_MODEL_ID}",
                None,
            ),
            (
                "PUT",
                "/admin/v1/routing/weights",
                {"weights": {"quality": 1, "tool_support": 0, "latency": 0}},
            ),
            (
                "PUT",
                "/admin/v1/routing/fallbacks",
                {"fallbacks": {MODEL: []}},
            ),
        ]

        before_provider = _admin(client, "GET", "/admin/v1/providers/google").json()
        before_key = _admin(client, "GET", "/admin/v1/providers/google/keys/primary").json()
        before_weights = _admin(client, "GET", "/admin/v1/routing/weights").json()

        for method, path, payload in stale_cases:
            response = _admin(client, method, path, revision=0, json=payload)
            assert response.status_code == 409, (method, path, response.text)
            assert response.json()["error"]["code"] == "revision_conflict"
            assert _revision(client) == 1

        assert _admin(client, "GET", "/admin/v1/providers/google").json() == before_provider
        assert _admin(client, "GET", "/admin/v1/providers/google/keys/primary").json() == before_key
        assert _admin(client, "GET", "/admin/v1/routing/weights").json() == before_weights

        rejections = _audit_items(client, outcome="rejected", limit=100)
        assert len(rejections) == len(stale_cases)
        _assert_closed_audit_shape(rejections)
        for rejection in rejections:
            assert rejection["reason_code"] == "revision_conflict"

        # Header and body revision disagreement is a 422, not a mutation.
        mismatch = client.put(
            "/admin/v1/providers/google",
            headers={**AUTH, "If-Match": "1"},
            json={"enabled": False, "expected_revision": 0},
        )
        assert mismatch.status_code == 422
        assert _revision(client) == 1

        # Missing revision is a 422 as well.
        missing = client.put(
            "/admin/v1/providers/google",
            headers=AUTH,
            json={"enabled": False},
        )
        assert missing.status_code == 422
        assert _revision(client) == 1


def model_body_to_payload(model_body: dict[str, Any]) -> dict[str, Any]:
    return {
        key: model_body[key]
        for key in (
            "id",
            "provider",
            "provider_id",
            "capabilities",
            "routing",
            "fallback_models",
            "cooldown_seconds",
            "quota",
            "key_aliases",
        )
    }


def test_audit_append_failure_rolls_back_mutation_and_snapshot(
    mut_app: tuple[Callable[[], FastAPI], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, db_path = mut_app
    with TestClient(factory()) as client:
        original_append = SqliteAuditRepository.append

        async def failing_append(self: Any, event: AuditEventInput) -> Any:
            raise StorageUnavailableError("injected audit failure")

        monkeypatch.setattr(SqliteAuditRepository, "append", failing_append)
        try:
            response = _admin(
                client,
                "PUT",
                "/admin/v1/providers/google",
                revision=0,
                json={"enabled": False},
            )
        finally:
            monkeypatch.setattr(SqliteAuditRepository, "append", original_append)

        assert response.status_code == 503
        assert response.json()["error"]["code"] == "storage_unavailable"
        assert _revision(client) == 0
        provider = _admin(client, "GET", "/admin/v1/providers/google").json()
        assert provider["enabled"] is True
        assert client.app.state.runtime_snapshot.revision == 0
        assert client.app.state.runtime_snapshot.is_provider_enabled("google") is True

        connection = sqlite3.connect(db_path)
        try:
            managed = connection.execute("select count(*) from managed_configs").fetchone()
        finally:
            connection.close()
        assert managed == (0,)


# ---------------------------------------------------------------------------
# T126/T127: audit rejection/retention/privacy
# ---------------------------------------------------------------------------


def test_rejected_mutations_are_single_content_free_audit_rows(
    mut_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = mut_app
    sentinel = "rejected-body-secret-4d81"
    with TestClient(factory()) as client:
        forbidden = _admin(
            client,
            "PUT",
            "/admin/v1/providers/google",
            revision=0,
            json={"enabled": "not-a-bool", "api_key": sentinel},
        )
        assert forbidden.status_code == 422
        assert sentinel not in forbidden.text

        not_found = _admin(
            client,
            "GET",
            "/admin/v1/providers/google/keys/missing",
        )
        assert not_found.status_code == 404

        bad_model = _admin(
            client,
            "DELETE",
            "/admin/v1/models/google/does-not-exist",
            revision=0,
        )
        assert bad_model.status_code == 404

        stale = _admin(
            client,
            "PUT",
            "/admin/v1/providers/google",
            revision=99,
            json={"enabled": False},
        )
        assert stale.status_code == 409

        items = _audit_items(client, limit=100)
        rejected = [item for item in items if item["outcome"] == "rejected"]
        assert len(rejected) == 3, rejected
        _assert_closed_audit_shape(rejected)
        assert sentinel not in _audit_json(client)
        assert _revision(client) == 0


def test_retention_pruning_removes_only_expired_rows_and_audits(
    mut_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, db_path = mut_app
    with TestClient(factory()) as client:
        old = AuditEventInput(
            occurred_at=__import__("datetime").datetime(
                2020, 1, 1, tzinfo=__import__("datetime").UTC
            ),
            actor="operator",
            action="old.event",
            resource_type="test",
            resource_id="old",
            outcome=AuditOutcome.SUCCESS,
            correlation_id="old-correlation",
        )
        asyncio.run(client.app.state.storage.audit.append(old))

        before_count = client.get("/admin/v1/audit", params={"limit": 1}, headers=AUTH).json()[
            "total"
        ]
        assert any(
            item["action"] == "old.event" for item in _audit_items(client, action="old.event")
        )

        pruned = _admin(
            client,
            "POST",
            "/admin/v1/audit/prune",
            json={"retention_days": 90},
        )
        assert pruned.status_code == 200, pruned.text
        assert pruned.json()["retention_days"] == 90
        assert pruned.json()["pruned_count"] == 1
        assert _audit_items(client, action="old.event") == []
        maintain = _audit_items(client, action="audit.prune")
        assert maintain
        assert maintain[0]["outcome"] == "success"
        assert maintain[0]["reason_code"] == "retention_pruned"
        assert maintain[0]["changed_fields"] == ["pruned_1"]
        after_count = client.get("/admin/v1/audit", params={"limit": 1}, headers=AUTH).json()[
            "total"
        ]
        assert after_count == before_count  # old removed, prune event appended

        invalid = _admin(client, "POST", "/admin/v1/audit/prune", json={"retention_days": 0})
        assert invalid.status_code == 422

        # No individual audit update/delete surface exists.
        for method in ("PUT", "PATCH", "DELETE"):
            assert _admin(client, method, "/admin/v1/audit").status_code == 405
            assert _admin(client, method, "/admin/v1/audit/1").status_code in (
                404,
                405,
            )

        connection = sqlite3.connect(db_path)
        try:
            columns = [
                row[1] for row in connection.execute("pragma table_info(audit_events)").fetchall()
            ]
        finally:
            connection.close()
        assert columns == [
            "id",
            "occurred_at",
            "actor",
            "action",
            "resource_type",
            "resource_id",
            "outcome",
            "correlation_id",
            "revision",
            "changed_fields",
            "key_version_id",
            "reason_code",
        ]


@respx.mock
def test_retention_failure_at_startup_and_on_prune_never_blocks_serving(
    workdir: Path,
    tmp_path: Path,
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_config()
    set_api_key()
    monkeypatch.setenv("ROUTER_DB_PATH", str(tmp_path / "router.db"))
    monkeypatch.setenv(ADMIN_TOKEN_ENV, ADMIN_TOKEN)
    monkeypatch.setenv("ROUTER_KEY_RING_ACTIVE", "v1")
    monkeypatch.setenv("ROUTER_KEY_RING_V1", _b64_key(1))
    route = respx.post(GENERATE_URL).mock(return_value=httpx.Response(200, json=_gemini_ok()))

    original_prune = SqliteAuditRepository.prune_older_than

    async def failing_prune(self: Any, cutoff: Any) -> int:
        raise StorageUnavailableError("injected retention failure")

    monkeypatch.setattr(SqliteAuditRepository, "prune_older_than", failing_prune)
    try:
        with TestClient(create_app()) as client:
            assert _dispatch(client).status_code == 200
            assert route.called
            prune = _admin(client, "POST", "/admin/v1/audit/prune", json={"retention_days": 90})
            assert prune.status_code == 503
            assert _dispatch(client).status_code == 200
    finally:
        monkeypatch.setattr(SqliteAuditRepository, "prune_older_than", original_prune)


# ---------------------------------------------------------------------------
# T125/T127: in-flight snapshot isolation and restart persistence
# ---------------------------------------------------------------------------


async def test_in_flight_unary_and_streaming_requests_keep_starting_snapshot(
    two_model_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = two_model_app
    app = factory()
    unary_started = asyncio.Event()
    unary_release = asyncio.Event()
    stream_started = asyncio.Event()
    stream_release = asyncio.Event()
    pro_stream_url = (
        f"{GOOGLE_API_BASE}/v1beta/models/{PRO_PROVIDER_MODEL_ID}:streamGenerateContent?alt=sse"
    )
    flash_stream_url = (
        f"{GOOGLE_API_BASE}/v1beta/models/{PROVIDER_MODEL_ID}:streamGenerateContent?alt=sse"
    )
    sse_body = (
        'data: {"candidates": [{"content": {"parts": [{"text": "streamed"}], '
        '"role": "model"}, "finishReason": "STOP", "index": 0}], '
        '"usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2, '
        '"totalTokenCount": 5}}\n\n'
    )

    async def slow_unary(request: httpx.Request) -> httpx.Response:
        unary_started.set()
        await unary_release.wait()
        return httpx.Response(200, json=_gemini_ok("pro"))

    async def slow_stream(request: httpx.Request) -> httpx.Response:
        stream_started.set()
        await stream_release.wait()
        return httpx.Response(
            200, content=sse_body.encode(), headers={"content-type": "text/event-stream"}
        )

    with respx.mock(assert_all_called=False) as mock:
        pro_unary = mock.post(PRO_GENERATE_URL).mock(side_effect=slow_unary)
        flash_unary = mock.post(GENERATE_URL).mock(
            return_value=httpx.Response(200, json=_gemini_ok("flash"))
        )
        pro_stream = mock.post(pro_stream_url).mock(side_effect=slow_stream)
        flash_stream = mock.post(flash_stream_url).mock(
            return_value=httpx.Response(
                200,
                content=sse_body.encode(),
                headers={"content-type": "text/event-stream"},
            )
        )

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                # Unary request starts under quality weight (pro).
                unary_task = asyncio.create_task(
                    client.post(
                        "/v1/chat/completions",
                        json={
                            "model": "free",
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                    )
                )
                await unary_started.wait()

                switched = await client.put(
                    "/admin/v1/routing/weights",
                    headers={**AUTH, "If-Match": "0"},
                    json={
                        "weights": {
                            "quality": 0.0,
                            "tool_support": 0.0,
                            "latency": 1.0,
                        },
                        "latency_ceiling_ms": 5000,
                    },
                )
                assert switched.status_code == 200, switched.text
                assert switched.json()["revision"] == 1

                unary_release.set()
                unary_response = await unary_task
                assert unary_response.status_code == 200, unary_response.text
                assert unary_response.json()["model"] == PRO_MODEL
                assert pro_unary.call_count == 1
                assert flash_unary.call_count == 0

                # Subsequent unary request uses the new latency-weighted snapshot.
                next_unary = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "free",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert next_unary.status_code == 200
                assert next_unary.json()["model"] == MODEL
                assert flash_unary.call_count == 1

                # Restore quality weight, then hold a streaming request in flight.
                restored = await client.put(
                    "/admin/v1/routing/weights",
                    headers={**AUTH, "If-Match": "1"},
                    json={
                        "weights": {
                            "quality": 1.0,
                            "tool_support": 0.0,
                            "latency": 0.0,
                        },
                        "latency_ceiling_ms": 5000,
                    },
                )
                assert restored.status_code == 200
                stream_task = asyncio.create_task(
                    client.post(
                        "/v1/chat/completions",
                        json={
                            "model": "free",
                            "stream": True,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                    )
                )
                await stream_started.wait()
                switched_again = await client.put(
                    "/admin/v1/routing/weights",
                    headers={**AUTH, "If-Match": "2"},
                    json={
                        "weights": {
                            "quality": 0.0,
                            "tool_support": 0.0,
                            "latency": 1.0,
                        },
                        "latency_ceiling_ms": 5000,
                    },
                )
                assert switched_again.status_code == 200
                stream_release.set()
                stream_response = await stream_task
                assert stream_response.status_code == 200
                assert "streamed" in stream_response.text
                assert pro_stream.call_count == 1
                assert flash_stream.call_count == 0

                next_stream = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "free",
                        "stream": True,
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert next_stream.status_code == 200
                assert "streamed" in next_stream.text
                assert flash_stream.call_count == 1


@respx.mock
def test_restart_restores_managed_keys_configuration_and_audit(
    mut_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, db_path = mut_app
    route = respx.post(GENERATE_URL).mock(return_value=httpx.Response(200, json=_gemini_ok()))
    with TestClient(factory()) as client:
        created = _admin(
            client,
            "POST",
            "/admin/v1/providers/google/keys",
            revision=0,
            json={"alias": "primary", "api_key": MANAGED_SECRET},
        )
        assert created.status_code == 200
        weights = _admin(
            client,
            "PUT",
            "/admin/v1/routing/weights",
            revision=1,
            json={
                "weights": {"quality": 0.7, "tool_support": 0.2, "latency": 0.1},
                "latency_ceiling_ms": 4200,
            },
        )
        assert weights.status_code == 200
        audit_before = client.get("/admin/v1/audit", params={"limit": 500}, headers=AUTH).json()
        assert _revision(client) == 2

    with TestClient(factory()) as client:
        assert _revision(client) == 2
        keys = _admin(client, "GET", "/admin/v1/providers/google/keys").json()["keys"]
        assert keys[0]["source"] == "managed_overriding_env"
        assert keys[0]["revision"] == 1
        weights_read = _admin(client, "GET", "/admin/v1/routing/weights").json()
        assert weights_read["weights"] == {
            "quality": 0.7,
            "tool_support": 0.2,
            "latency": 0.1,
        }
        assert weights_read["latency_ceiling_ms"] == 4200
        audit_after = client.get("/admin/v1/audit", params={"limit": 500}, headers=AUTH).json()
        # Startup retention appends one maintenance event on each boot.
        assert audit_after["total"] == audit_before["total"] + 1
        assert [item["id"] for item in audit_after["items"][1:]] == [
            item["id"] for item in audit_before["items"]
        ]
        assert audit_after["items"][0]["action"] == "audit.prune"
        assert audit_after["items"][0]["correlation_id"] == "startup"
        actions_before = {item["action"] for item in audit_before["items"]}
        actions_after = {item["action"] for item in audit_after["items"]}
        assert {"key.create", "routing.weights_update"} <= actions_before
        assert actions_before == actions_after

        assert _dispatch(client).status_code == 200
        assert route.calls[-1].request.headers["x-goog-api-key"] == MANAGED_SECRET
        assert (
            MANAGED_SECRET not in client.get("/admin/v1/providers/google/keys", headers=AUTH).text
        )
