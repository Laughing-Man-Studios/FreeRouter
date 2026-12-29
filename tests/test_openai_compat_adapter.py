"""Tests for OpenAICompatibleAdapter and shared ProviderPacer (T168)."""

from __future__ import annotations

import httpx
import pytest
import respx
from pydantic import SecretStr

from free_router.core.exceptions import (
    ProviderAuthError,
    ProviderRateLimitError,
    ProviderServerError,
    ProviderValidationError,
)
from free_router.core.normalization import NormalizedRequest
from free_router.keys.manager import KeyRef
from free_router.providers.openai_compat import OpenAICompatibleAdapter
from free_router.providers.pacing import (
    CONSERVATIVE_MIN_REQUEST_INTERVAL_MS,
    ProviderPacer,
    effective_min_interval_ms,
)
from free_router.providers.templates import ProviderCompliance, ProviderTemplate


def _key(alias: str = "primary") -> KeyRef:
    return KeyRef(
        provider="acme",
        model_id="acme-1",
        alias=alias,
        secret=SecretStr("test-secret-never-logged"),
    )


def _template(**overrides: object) -> ProviderTemplate:
    data: dict[str, object] = {
        "name": "acme",
        "display_name": "Acme",
        "protocol": "openai_compatible",
        "base_url": "https://api.acme.test",
    }
    data.update(overrides)
    return ProviderTemplate.model_validate(data)


def test_conservative_pacing_floor_enforced_in_code() -> None:
    unknown = ProviderCompliance(pooling_policy="unknown", min_request_interval_ms=0)
    prohibited = ProviderCompliance(pooling_policy="prohibited", min_request_interval_ms=0)
    permitted_zero = ProviderCompliance(pooling_policy="permitted", min_request_interval_ms=0)
    permitted_pos = ProviderCompliance(pooling_policy="permitted", min_request_interval_ms=250)

    assert effective_min_interval_ms(unknown) == CONSERVATIVE_MIN_REQUEST_INTERVAL_MS
    assert effective_min_interval_ms(prohibited) == CONSERVATIVE_MIN_REQUEST_INTERVAL_MS
    assert effective_min_interval_ms(permitted_zero) == 0
    assert effective_min_interval_ms(permitted_pos) == 250


async def test_pacer_spaces_requests_per_provider_independently() -> None:
    now = [10.0]
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    pacer = ProviderPacer(clock=lambda: now[0], sleep=fake_sleep)
    assert await pacer.pace("acme", 1000) == 0.0
    # Different provider is not blocked.
    assert await pacer.pace("other", 1000) == 0.0
    # Same provider within interval sleeps remaining time.
    now[0] += 0.25
    waited = await pacer.pace("acme", 1000)
    assert waited == pytest.approx(0.75)
    assert slept == [pytest.approx(0.75)]


@respx.mock
async def test_openai_compat_unary_and_streaming_and_errors() -> None:
    tpl = _template(
        extra_headers={"X-Title": "FreeRouter"},
        quirks={"include_usage_in_stream": "always"},
    )
    respx.post("https://api.acme.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "pong"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            },
        )
    )
    async with httpx.AsyncClient() as client:
        adapter = OpenAICompatibleAdapter(template=tpl, http_client=client)
        resp = await adapter.chat_completion(
            NormalizedRequest(model="acme/acme-1", messages=[{"role": "user", "content": "ping"}]),
            "acme-1",
            _key(),
        )
        assert resp.content == "pong"
        assert resp.usage is not None
        assert resp.usage.resolved_total() == 4

        # Stream response
        sse_body = (
            'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        respx.post("https://api.acme.test/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=sse_body,
            )
        )
        chunks = [
            c
            async for c in adapter.stream_chat_completion(
                NormalizedRequest(
                    model="acme/acme-1",
                    messages=[{"role": "user", "content": "hi"}],
                    stream=True,
                ),
                "acme-1",
                _key(),
            )
        ]
        assert "".join(c.delta for c in chunks) == "hi"
        assert any(c.finish_reason == "stop" for c in chunks)

        # Error classification: 429, 401, 400 context-length, 503 retryable, 500 non-retryable
        respx.post("https://api.acme.test/v1/chat/completions").mock(
            return_value=httpx.Response(429, headers={"Retry-After": "12"}, json={"error": {}})
        )
        with pytest.raises(ProviderRateLimitError) as exc_429:
            await adapter.chat_completion(
                NormalizedRequest(model="acme/acme-1", messages=[{"role": "user", "content": "x"}]),
                "acme-1",
                _key(),
            )
        assert exc_429.value.retry_after == 12.0

        respx.post("https://api.acme.test/v1/chat/completions").mock(
            return_value=httpx.Response(401, json={"error": {"code": "invalid_api_key"}})
        )
        with pytest.raises(ProviderAuthError):
            await adapter.chat_completion(
                NormalizedRequest(model="acme/acme-1", messages=[{"role": "user", "content": "x"}]),
                "acme-1",
                _key(),
            )

        respx.post("https://api.acme.test/v1/chat/completions").mock(
            return_value=httpx.Response(
                400, json={"error": {"message": "maximum context length exceeded"}}
            )
        )
        with pytest.raises(ProviderValidationError) as exc_400:
            await adapter.chat_completion(
                NormalizedRequest(model="acme/acme-1", messages=[{"role": "user", "content": "x"}]),
                "acme-1",
                _key(),
            )
        assert exc_400.value.context_length is True

        respx.post("https://api.acme.test/v1/chat/completions").mock(
            return_value=httpx.Response(503, json={"error": {"type": "overloaded"}})
        )
        with pytest.raises(ProviderServerError) as exc_503:
            await adapter.chat_completion(
                NormalizedRequest(model="acme/acme-1", messages=[{"role": "user", "content": "x"}]),
                "acme-1",
                _key(),
            )
        assert exc_503.value.retryable is True
