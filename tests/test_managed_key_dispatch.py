"""End-to-end tests for on-demand managed key decryption and precedence at dispatch."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from free_router.api.main import create_app
from free_router.db.engine import init_db_engine
from free_router.keys.errors import KeyRingConfigError
from free_router.keys.keyring import KeyRing
from free_router.keys.store import SecretStore
from free_router.providers.google.adapter import GOOGLE_API_BASE
from free_router.storage.sqlite import SqliteStorageBackend

MODEL = "google/gemini-3.5-flash-lite"
PROVIDER_MODEL_ID = "gemini-3.5-flash-lite"
GENERATE_URL = f"{GOOGLE_API_BASE}/v1beta/models/{PROVIDER_MODEL_ID}:generateContent"
STREAM_URL = f"{GOOGLE_API_BASE}/v1beta/models/{PROVIDER_MODEL_ID}:streamGenerateContent"


def _b64_key(byte_val: int) -> str:
    return base64.b64encode(bytes([byte_val]) * 32).decode("ascii")


def _gemini_ok() -> dict[str, object]:
    return {
        "candidates": [
            {
                "content": {"parts": [{"text": "ok"}], "role": "model"},
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 3,
            "candidatesTokenCount": 2,
            "totalTokenCount": 5,
        },
    }


def _seed_managed_key(
    db_path: Path,
    *,
    provider: str = "google",
    alias: str = "primary",
    plaintext: str = "managed-secret-value",
    enabled: bool = True,
    key_version_id: str = "v1",
    key_byte: int = 1,
) -> None:
    async def _run() -> None:
        engine = await init_db_engine(db_path)
        try:
            backend = SqliteStorageBackend(engine)
            ring = KeyRing.from_keys(
                active_version=key_version_id,
                keys={key_version_id: bytes([key_byte]) * 32},
            )
            store = SecretStore(backend, ring)
            await store.create_key(
                provider,
                alias,
                plaintext,
                enabled=enabled,
                expected_revision=0,
            )
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_managed_key_decrypts_on_demand_for_unary_and_streaming_without_env_key(
    tmp_path: Path,
    write_config: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_config()
    db_path = tmp_path / "router.db"
    _seed_managed_key(db_path, plaintext="managed-key-unary-stream")

    monkeypatch.delenv("GOOGLE_KEY_PRIMARY", raising=False)
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_KEY_RING_ACTIVE", "v1")
    monkeypatch.setenv("ROUTER_KEY_RING_V1", _b64_key(1))

    with respx.mock(assert_all_called=True) as mock:
        unary_route = mock.post(GENERATE_URL).mock(
            return_value=httpx.Response(200, json=_gemini_ok())
        )
        sse_body = f"data: {json.dumps(_gemini_ok())}\n\n"
        stream_route = mock.post(STREAM_URL).mock(
            return_value=httpx.Response(
                200,
                content=sse_body.encode("utf-8"),
                headers={"content-type": "text/event-stream"},
            )
        )

        with TestClient(create_app()) as client:
            r1 = client.post(
                "/v1/chat/completions",
                json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r1.status_code == 200
            assert unary_route.calls[0].request.headers["x-goog-api-key"] == (
                "managed-key-unary-stream"
            )

            r2 = client.post(
                "/v1/chat/completions",
                json={
                    "model": MODEL,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert r2.status_code == 200
            assert stream_route.calls[0].request.headers["x-goog-api-key"] == (
                "managed-key-unary-stream"
            )


def test_managed_key_overrides_env_and_disabled_never_falls_back(
    tmp_path: Path,
    write_config: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_config()
    db_path = tmp_path / "router.db"
    _seed_managed_key(db_path, plaintext="managed-key-wins", enabled=False)

    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "env-fallback-must-not-be-used")
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_KEY_RING_ACTIVE", "v1")
    monkeypatch.setenv("ROUTER_KEY_RING_V1", _b64_key(1))

    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(GENERATE_URL).mock(return_value=httpx.Response(200, json=_gemini_ok()))
        with TestClient(create_app()) as client:
            resp = client.post(
                "/v1/chat/completions",
                json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
            )
            assert resp.status_code == 503
            assert route.call_count == 0


def test_deleting_managed_key_restores_env_key(
    tmp_path: Path,
    write_config: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_config()
    db_path = tmp_path / "router.db"
    _seed_managed_key(db_path, plaintext="managed-key-temporary", enabled=True)

    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "env-key-restored")
    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_KEY_RING_ACTIVE", "v1")
    monkeypatch.setenv("ROUTER_KEY_RING_V1", _b64_key(1))

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(GENERATE_URL).mock(return_value=httpx.Response(200, json=_gemini_ok()))
        with TestClient(create_app()) as client:
            r1 = client.post(
                "/v1/chat/completions",
                json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r1.status_code == 200
            assert route.calls[0].request.headers["x-goog-api-key"] == "managed-key-temporary"

            # Delete managed record and sync KeyManager eligibility.
            asyncio.run(
                client.app.state.secret_store.delete_key("google", "primary", expected_revision=1)
            )
            asyncio.run(
                client.app.state.dispatcher.key_manager.sync_managed_state(
                    "google", "primary", enabled=None
                )
            )

            r2 = client.post(
                "/v1/chat/completions",
                json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r2.status_code == 200
            assert route.calls[1].request.headers["x-goog-api-key"] == "env-key-restored"


def test_startup_fails_closed_when_managed_key_version_missing_from_ring(
    tmp_path: Path,
    write_config: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_config()
    db_path = tmp_path / "router.db"
    _seed_managed_key(db_path, plaintext="managed-key", key_version_id="v1", key_byte=1)

    monkeypatch.setenv("ROUTER_DB_PATH", str(db_path))
    monkeypatch.setenv("ROUTER_KEY_RING_ACTIVE", "v2")
    monkeypatch.setenv("ROUTER_KEY_RING_V2", _b64_key(2))

    with pytest.raises(KeyRingConfigError, match="v1"), TestClient(create_app()):
        pass
