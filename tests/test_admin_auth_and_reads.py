"""Admin API authentication and read-surface tests (Issue #29, T121-T123)."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from free_router.api.main import create_app
from free_router.core.admin_auth import (
    ADMIN_TOKEN_ENV,
    ADMIN_TOKEN_FILE_ENV,
    AdminCredential,
    load_admin_credential_from_env,
)
from free_router.core.config import ConfigError
from free_router.core.telemetry import Observation, Outcome
from free_router.db.engine import init_db_engine
from free_router.providers.google.adapter import GOOGLE_API_BASE
from free_router.storage.models import StorageHealth
from free_router.storage.sqlite import SqliteStorageBackend

ADMIN_TOKEN = "admin-token-sentinel-9f3a"
AUTH = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
MODEL = "google/gemini-3.5-flash-lite"
GENERATE_URL = f"{GOOGLE_API_BASE}/v1beta/models/gemini-3.5-flash-lite:generateContent"

ADMIN_ENDPOINTS: list[tuple[str, str]] = [
    ("GET", "/admin/v1/providers"),
    ("GET", "/admin/v1/providers/google"),
    ("PUT", "/admin/v1/providers/google"),
    ("GET", "/admin/v1/providers/google/keys"),
    ("POST", "/admin/v1/providers/google/keys"),
    ("GET", "/admin/v1/providers/google/keys/primary"),
    ("PUT", "/admin/v1/providers/google/keys/primary"),
    ("PATCH", "/admin/v1/providers/google/keys/primary"),
    ("DELETE", "/admin/v1/providers/google/keys/primary"),
    ("GET", "/admin/v1/key-ring"),
    ("POST", "/admin/v1/key-ring/rotate"),
    ("GET", "/admin/v1/models"),
    ("PUT", f"/admin/v1/models/{MODEL}/capabilities"),
    ("GET", f"/admin/v1/models/{MODEL}"),
    ("PUT", f"/admin/v1/models/{MODEL}"),
    ("DELETE", f"/admin/v1/models/{MODEL}"),
    ("GET", "/admin/v1/quotas"),
    ("PUT", "/admin/v1/quotas"),
    ("PUT", f"/admin/v1/quotas/models/{MODEL}"),
    ("GET", "/admin/v1/cooldowns"),
    ("PUT", "/admin/v1/cooldowns"),
    ("PUT", f"/admin/v1/cooldowns/models/{MODEL}"),
    ("DELETE", "/admin/v1/cooldowns/active/google/gemini-3.5-flash-lite"),
    ("GET", "/admin/v1/routing/weights"),
    ("PUT", "/admin/v1/routing/weights"),
    ("GET", "/admin/v1/routing/fallbacks"),
    ("PUT", "/admin/v1/routing/fallbacks"),
    ("GET", "/admin/v1/status"),
    ("GET", "/admin/v1/health"),
    ("GET", "/admin/v1/stats"),
    ("GET", "/admin/v1/audit"),
    ("POST", "/admin/v1/audit/prune"),
]


def _b64_key(byte_val: int = 1) -> str:
    return base64.b64encode(bytes([byte_val]) * 32).decode("ascii")


@pytest.fixture
def admin_app(
    workdir: Path,
    tmp_path: Path,
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[Callable[[], FastAPI], Path]]:
    """A factory for an app with admin auth and a runtime key ring configured."""
    write_config()
    set_api_key()
    db_path = tmp_path / "router.db"
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv(ADMIN_TOKEN_ENV, ADMIN_TOKEN)
    monkeypatch.setenv("ROUTER_KEY_RING_ACTIVE", "v1")
    monkeypatch.setenv("ROUTER_KEY_RING_V1", _b64_key(1))
    yield create_app, db_path


def _call(client: TestClient, method: str, path: str, **kwargs: Any) -> httpx.Response:
    return client.request(method, path, **kwargs)


# ---------------------------------------------------------------------------
# T121: authentication and error envelope
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path"), ADMIN_ENDPOINTS)
def test_missing_token_rejected_on_every_admin_route(
    admin_app: tuple[Callable[[], FastAPI], Path], method: str, path: str
) -> None:
    factory, _ = admin_app
    with TestClient(factory()) as client:
        response = _call(client, method, path)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    body = response.json()["error"]
    assert body["code"] == "unauthorized"
    assert isinstance(body["message"], str) and body["message"]
    assert isinstance(body["request_id"], str) and body["request_id"]


@pytest.mark.parametrize(
    ("authorization", "fragment"),
    [
        ("Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        (f"Bearer {ADMIN_TOKEN}-wrong", f"{ADMIN_TOKEN}-wrong"),
        ("Bearer", "Bearer"),
        ("", ""),
    ],
)
def test_invalid_or_non_bearer_auth_rejected_without_echo(
    admin_app: tuple[Callable[[], FastAPI], Path], authorization: str, fragment: str
) -> None:
    factory, _ = admin_app
    with TestClient(factory()) as client:
        response = client.get(
            "/admin/v1/status",
            headers={"Authorization": authorization} if authorization else {},
        )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    error = response.json()["error"]
    assert error["code"] == "unauthorized"
    assert ADMIN_TOKEN not in response.text
    if fragment and fragment != "Bearer":
        assert fragment not in response.text


def test_authentication_precedes_body_validation(
    admin_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = admin_app
    secret_marker = "raw-secret-marker-should-not-echo"
    with TestClient(factory()) as client:
        response = client.post(
            "/admin/v1/providers/google/keys",
            content=f'{{"alias": "bad", "api_key": "{secret_marker}"',
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 401
    assert secret_marker not in response.text


def test_credential_is_redacted_and_verifies_constant_time() -> None:
    credential = AdminCredential(_token_bytes=b"super-secret-token", source="env")
    token_text = "super-secret-token"
    assert credential.verify(token_text)
    assert not credential.verify("wrong")
    assert not credential.verify("")
    assert token_text not in repr(credential)
    assert token_text not in str(credential)
    assert "<redacted>" in repr(credential)


def test_credential_verify_uses_hmac_compare_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[bytes, bytes]] = []
    original = __import__("hmac").compare_digest

    def spy(a: Any, b: Any) -> bool:
        calls.append((bytes(a), bytes(b)))
        return bool(original(a, b))

    monkeypatch.setattr("free_router.core.admin_auth.hmac.compare_digest", spy)
    credential = AdminCredential(_token_bytes=b"token-1", source="env")
    assert credential.verify("token-1")
    assert calls == [(b"token-1", b"token-1")]


@respx.mock
def test_unconfigured_admin_allows_request_plane_while_admin_returns_503(
    ready_app: Callable[[], FastAPI],
) -> None:
    respx.post(GENERATE_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": "ok"}], "role": "model"},
                        "finishReason": "STOP",
                        "index": 0,
                    }
                ]
            },
        )
    )
    with TestClient(ready_app()) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/v1/models").status_code == 200
        assert (
            client.post(
                "/v1/chat/completions",
                json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
            ).status_code
            == 200
        )
        for method, path in ADMIN_ENDPOINTS:
            response = _call(client, method, path, headers=AUTH)
            assert response.status_code == 503, (method, path, response.text)
            assert response.json()["error"]["code"] == "admin_unconfigured"


@pytest.mark.parametrize(
    ("env", "label"),
    [
        ({ADMIN_TOKEN_ENV: ""}, "empty"),
        ({ADMIN_TOKEN_ENV: "   "}, "whitespace"),
        ({ADMIN_TOKEN_ENV: "a\nb"}, "newline"),
        ({ADMIN_TOKEN_ENV: "a\x00b"}, "nul"),
        ({ADMIN_TOKEN_ENV: " leading"}, "leading"),
        ({ADMIN_TOKEN_ENV: "token", ADMIN_TOKEN_FILE_ENV: "both"}, "both"),
        ({ADMIN_TOKEN_FILE_ENV: ""}, "empty_file"),
    ],
)
def test_malformed_admin_credential_environment_fails_closed(
    env: dict[str, str], label: str
) -> None:
    with pytest.raises(ConfigError):
        load_admin_credential_from_env(env)


def test_unreadable_or_malformed_token_file_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "missing-token"
    with pytest.raises(ConfigError):
        load_admin_credential_from_env({ADMIN_TOKEN_FILE_ENV: str(missing)})

    malformed = tmp_path / "bad-token"
    malformed.write_text("line1\nline2\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_admin_credential_from_env({ADMIN_TOKEN_FILE_ENV: str(malformed)})

    valid = tmp_path / "token"
    valid.write_text("mounted-token\n", encoding="utf-8")
    credential = load_admin_credential_from_env({ADMIN_TOKEN_FILE_ENV: str(valid)})
    assert credential is not None
    assert credential.verify("mounted-token")
    assert credential.source == "file"


@pytest.mark.parametrize(
    "malformed_env",
    [
        {ADMIN_TOKEN_ENV: ""},
        {ADMIN_TOKEN_ENV: "bad\nvalue"},
        {ADMIN_TOKEN_ENV: "token", ADMIN_TOKEN_FILE_ENV: "also-set"},
    ],
)
def test_startup_fails_closed_on_malformed_admin_credential(
    workdir: Path,
    tmp_path: Path,
    write_config: Callable[..., Path],
    set_api_key: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    malformed_env: dict[str, str],
) -> None:
    write_config()
    set_api_key()
    monkeypatch.setenv("ROUTER_DB_PATH", str(tmp_path / "router.db"))
    for key, value in malformed_env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ConfigError), TestClient(create_app()):
        pass


# ---------------------------------------------------------------------------
# T122/T123: authenticated reads and privacy
# ---------------------------------------------------------------------------


def test_authorized_read_surface_returns_accurate_metadata(
    admin_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = admin_app
    with TestClient(factory()) as client:
        providers = client.get("/admin/v1/providers", headers=AUTH)
        assert providers.status_code == 200
        provider_rows = {p["provider"]: p for p in providers.json()["providers"]}
        google = provider_rows["google"]
        assert google["enabled"] is True
        assert google["key_cap"] == 2
        assert google["models"] == [MODEL]
        assert google["key_aliases"] == ["primary"]
        assert google["managed_key_count"] == 0

        detail = client.get("/admin/v1/providers/google", headers=AUTH)
        assert detail.status_code == 200
        assert detail.json()["provider"] == "google"

        keys = client.get("/admin/v1/providers/google/keys", headers=AUTH)
        assert keys.status_code == 200
        assert keys.json()["keys"] == [
            {
                "provider": "google",
                "alias": "primary",
                "source": "environment",
                "enabled": True,
                "schema_version": None,
                "key_version_id": None,
                "revision": None,
                "created_at": None,
                "updated_at": None,
            }
        ]
        assert "test-google-key-primary" not in keys.text

        single = client.get("/admin/v1/providers/google/keys/primary", headers=AUTH)
        assert single.status_code == 200
        assert single.json()["alias"] == "primary"
        assert "test-google-key-primary" not in single.text

        key_ring = client.get("/admin/v1/key-ring", headers=AUTH)
        assert key_ring.status_code == 200
        assert key_ring.json()["active_version"] == "v1"
        assert key_ring.json()["configured_versions"] == ["v1"]
        assert key_ring.json()["retirable_versions"] == []

        models = client.get("/admin/v1/models", headers=AUTH)
        assert models.status_code == 200
        assert models.json()["revision"] == 0
        assert [m["id"] for m in models.json()["models"]] == [MODEL]
        model = client.get(f"/admin/v1/models/{MODEL}", headers=AUTH)
        assert model.status_code == 200
        assert model.json()["managed"] is False
        assert model.json()["capabilities"]["context_window"]["value"] == 1048576

        quotas = client.get("/admin/v1/quotas", headers=AUTH)
        assert quotas.status_code == 200
        assert quotas.json()["revision"] == 0
        assert quotas.json()["models"][0]["id"] == MODEL

        cooldowns = client.get("/admin/v1/cooldowns", headers=AUTH)
        assert cooldowns.status_code == 200
        assert cooldowns.json()["active_cooldowns"] == []
        assert cooldowns.json()["active_breakers"] == []
        assert cooldowns.json()["models"][0]["id"] == MODEL

        weights = client.get("/admin/v1/routing/weights", headers=AUTH)
        assert weights.status_code == 200
        assert weights.json()["enabled"] is True
        assert weights.json()["weights"]["quality"] == pytest.approx(0.6)
        assert weights.json()["latency_ceiling_ms"] == 5000

        fallbacks = client.get("/admin/v1/routing/fallbacks", headers=AUTH)
        assert fallbacks.status_code == 200
        assert fallbacks.json()["fallbacks"] == {MODEL: []}

        status = client.get("/admin/v1/status", headers=AUTH)
        assert status.status_code == 200
        status_body = status.json()
        assert status_body["status"] == "ok"
        assert status_body["backend"] == "sqlite"
        assert status_body["model_count"] == 1
        assert status_body["managed_key_count"] == 0
        assert status_body["routing_enabled"] is True
        assert status_body["key_ring_active_version"] == "v1"
        assert status_body["audit_retention_days"] == 90

        audit = client.get("/admin/v1/audit", headers=AUTH)
        assert audit.status_code == 200
        assert audit.json()["retention_days"] == 90
        assert audit.json()["total"] >= 1
        assert all(
            set(item)
            == {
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
            for item in audit.json()["items"]
        )


def test_health_is_unauthenticated_and_distinct_from_admin_health(
    admin_app: tuple[Callable[[], FastAPI], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    factory, _ = admin_app
    with TestClient(factory()) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        admin_health = client.get("/admin/v1/health", headers=AUTH)
        assert admin_health.status_code == 200
        body = admin_health.json()
        assert body["healthy"] is True
        assert body["storage"]["backend"] == "sqlite"
        assert "schema_revision" in body["storage"]
        assert "latency_ms" in body["storage"]
        assert body["key_ring"]["configured"] is True
        assert body["key_ring"]["active_version"] == "v1"
        assert body["revision"] == 0

        async def degraded() -> StorageHealth:
            return StorageHealth(
                backend="sqlite",
                healthy=False,
                schema_revision="bad",
                latency_ms=2.5,
                diagnostics={"wal": True},
                error_code="storage_unavailable",
                detail="storage unavailable",
            )

        monkeypatch.setattr(client.app.state.storage, "health_check", degraded)
        unhealthy = client.get("/admin/v1/health", headers=AUTH)
        assert unhealthy.status_code == 503
        assert unhealthy.json()["healthy"] is False
        assert client.get("/health").status_code == 200


@respx.mock
def test_statistics_are_aggregate_only_and_never_expose_content(
    admin_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, db_path = admin_app
    prompt_sentinel = "prompt-content-sentinel-71a2"
    completion_sentinel = "completion-content-sentinel-55bf"

    async def seed() -> None:
        engine = await init_db_engine(db_path)
        try:
            backend = SqliteStorageBackend(engine)
            await backend.metrics.write_observation(
                Observation(
                    provider="google",
                    model_id="gemini-3.5-flash-lite",
                    outcome=Outcome.SUCCESS,
                    latency_ms=120.0,
                ),
                {
                    "provider": "google",
                    "model_id": "gemini-3.5-flash-lite",
                    "latency_ms": 120.0,
                    "ttfb_ms": None,
                    "success_rate": 1.0,
                    "tool_success_rate": None,
                    "quota_error_ratio": None,
                    "latency_samples": 1,
                    "outcome_samples": 1,
                    "tool_samples": 0,
                    "quota_samples": 0,
                    "latency_updated_at": datetime.now(UTC).isoformat(),
                    "ttfb_updated_at": None,
                    "outcome_updated_at": datetime.now(UTC).isoformat(),
                    "tool_updated_at": None,
                    "quota_updated_at": None,
                    "updated_at": datetime.now(UTC).isoformat(),
                },
            )
        finally:
            await engine.dispose()

    asyncio.run(seed())

    respx.post(GENERATE_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"text": completion_sentinel}],
                            "role": "model",
                        },
                        "finishReason": "STOP",
                        "index": 0,
                    }
                ]
            },
        )
    )
    with TestClient(factory()) as client:
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": MODEL,
                "messages": [{"role": "user", "content": prompt_sentinel}],
            },
        )
        assert response.status_code == 200
        stats = client.get("/admin/v1/stats", headers=AUTH)
        assert stats.status_code == 200
        body = stats.json()
        assert body["summary"]["total_requests"] == 1
        assert body["summary"]["by_provider"] == {"google": 1}
        assert body["summary"]["by_outcome"] == {"success": 1}
        assert body["models"][0]["provider"] == "google"
        assert prompt_sentinel not in stats.text
        assert completion_sentinel not in stats.text

        audit = client.get("/admin/v1/audit", headers=AUTH)
        assert prompt_sentinel not in audit.text
        assert completion_sentinel not in audit.text


def test_authorized_not_found_returns_safe_envelope(
    admin_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = admin_app
    with TestClient(factory()) as client:
        response = client.get("/admin/v1/providers/unknown", headers=AUTH)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "provider_not_found"
        assert "unknown" not in response.json()["error"]["message"]

        missing_key = client.get("/admin/v1/providers/google/keys/missing", headers=AUTH)
        assert missing_key.status_code == 404
        assert missing_key.json()["error"]["code"] == "key_not_found"

        missing_model = client.get("/admin/v1/models/nope", headers=AUTH)
        assert missing_model.status_code == 404
        assert missing_model.json()["error"]["code"] == "model_not_found"


def test_unauthenticated_auth_failure_is_audited_content_free(
    admin_app: tuple[Callable[[], FastAPI], Path],
    json_logs: Any,
) -> None:
    factory, _ = admin_app
    with TestClient(factory()) as client:
        response = client.get(
            "/admin/v1/status",
            headers={"Authorization": "Bearer wrong-secret-token"},
        )
        assert response.status_code == 401
        audit = client.get(
            "/admin/v1/audit",
            params={"action": "auth.failed"},
            headers=AUTH,
        )
        assert audit.status_code == 200
        items = audit.json()["items"]
        assert items
        latest = items[0]
        assert latest["actor"] == "anonymous"
        assert latest["action"] == "auth.failed"
        assert latest["outcome"] == "failed"
        assert latest["resource_type"] == "admin_auth"
        assert latest["reason_code"] == "invalid_token"
        assert "wrong-secret-token" not in audit.text
        assert latest["correlation_id"]

    rendered = "\n".join(line for line in json_logs.lines)
    assert "wrong-secret-token" not in rendered


def test_admin_body_validation_error_is_422_envelope_and_audited(
    admin_app: tuple[Callable[[], FastAPI], Path],
) -> None:
    factory, _ = admin_app
    secret_marker = "api-key-body-sentinel-42c1"
    with TestClient(factory()) as client:
        response = client.post(
            "/admin/v1/providers/google/keys",
            headers={**AUTH, "X-Request-ID": "req-validation-1"},
            json={"alias": "primary", "api_key": secret_marker, "unknown": True},
        )
        assert response.status_code == 422
        body = response.json()["error"]
        assert body["code"] == "validation_error"
        assert secret_marker not in response.text
        assert body["request_id"] == "req-validation-1"

        # Audit filter does not expose a correlation_id filter; scan client-side.
        all_audit = client.get("/admin/v1/audit", headers=AUTH).json()["items"]
        matching = [item for item in all_audit if item["correlation_id"] == "req-validation-1"]
        assert len(matching) == 1
        assert matching[0]["outcome"] == "rejected"
        assert matching[0]["reason_code"] == "validation_error"
        assert secret_marker not in json.dumps(matching)

        # No arbitrary audit update/delete surface.
        for method in ("PUT", "PATCH", "DELETE"):
            denied = client.request(method, "/admin/v1/audit/1", headers=AUTH)
            assert denied.status_code in (404, 405)
