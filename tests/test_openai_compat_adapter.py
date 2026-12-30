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


@respx.mock
async def test_openai_compat_malformed_responses_and_list_models() -> None:
    tpl = _template()
    async with httpx.AsyncClient() as client:
        adapter = OpenAICompatibleAdapter(template=tpl, http_client=client)

        # Malformed unary tool call (function: null) -> ProviderServerError(invalid_response)
        for bad_body in (
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [{"id": "1", "function": None}],
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [{"id": "1", "function": {"name": 123}}],
                        }
                    }
                ]
            },
            {"choices": [{"message": {"role": "assistant", "tool_calls": "bad"}}]},
            {"choices": "not-a-list"},
        ):
            respx.post("https://api.acme.test/v1/chat/completions").mock(
                return_value=httpx.Response(200, json=bad_body)
            )
            with pytest.raises(ProviderServerError) as exc:
                await adapter.chat_completion(
                    NormalizedRequest(
                        model="acme/acme-1", messages=[{"role": "user", "content": "x"}]
                    ),
                    "acme-1",
                    _key(),
                )
            assert exc.value.failure_kind == "invalid_response"

        # Malformed streaming tool_calls delta -> ProviderServerError(invalid_response)
        bad_sse = (
            'data: {"choices":[{"delta":{"tool_calls":'
            '[{"index":0,"id":"c1","function":{"name":123}}]}}]}\n\n'
            "data: [DONE]\n\n"
        )
        respx.post("https://api.acme.test/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, headers={"content-type": "text/event-stream"}, text=bad_sse
            )
        )
        with pytest.raises(ProviderServerError) as s_exc:
            async for _ in adapter.stream_chat_completion(
                NormalizedRequest(
                    model="acme/acme-1", messages=[{"role": "user", "content": "x"}], stream=True
                ),
                "acme-1",
                _key(),
            ):
                pass
        assert s_exc.value.failure_kind == "invalid_response"

        # Malformed SSE JSON -> ProviderServerError(invalid_response)
        respx.post("https://api.acme.test/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, headers={"content-type": "text/event-stream"}, text="data: {bad\n\n"
            )
        )
        with pytest.raises(ProviderServerError) as sse_exc:
            async for _ in adapter.stream_chat_completion(
                NormalizedRequest(
                    model="acme/acme-1", messages=[{"role": "user", "content": "x"}], stream=True
                ),
                "acme-1",
                _key(),
            ):
                pass
        assert sse_exc.value.failure_kind == "invalid_response"

        # list_models valid vs malformed payloads
        respx.get("https://api.acme.test/v1/models").mock(
            return_value=httpx.Response(200, json={"data": [{"id": "m1"}, {"id": "m2"}]})
        )
        assert await adapter.list_models(_key()) == ["m1", "m2"]

        for bad_models in ({}, {"data": "nope"}, {"data": [{"name": "missing-id"}]}, ["list"]):
            respx.get("https://api.acme.test/v1/models").mock(
                return_value=httpx.Response(200, json=bad_models)
            )
            with pytest.raises(ProviderServerError) as m_exc:
                await adapter.list_models(_key())
            assert m_exc.value.failure_kind == "invalid_response"


@respx.mock
async def test_openai_compat_vision_tool_history_and_quirks() -> None:
    tpl = _template(
        quirks={
            "supports_system_role": False,
            "include_usage_in_stream": "never",
            "retry_after_header": "X-Custom-Retry",
            "error_envelope_variant": "message_only",
        }
    )
    captured: list[dict[str, object]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        import json

        captured.append(json.loads(request.content.decode("utf-8")))
        if captured[-1].get("stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text='data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n',
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "done"}}]},
        )

    respx.post("https://api.acme.test/v1/chat/completions").mock(side_effect=_handler)
    async with httpx.AsyncClient() as client:
        adapter = OpenAICompatibleAdapter(template=tpl, http_client=client)
        req = NormalizedRequest(
            model="acme/acme-1",
            messages=[
                {"role": "system", "content": "Be terse."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Look"},
                        {"type": "input_image", "input_image": "data:image/png;base64,AA=="},
                    ],
                },
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "ping", "arguments": "{}"},
                            "extra_content": {"google": {"thought_signature": "sig"}},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "name": "ping", "content": "pong"},
            ],
        )
        await adapter.chat_completion(req, "acme-1", _key())
        sent_msgs = captured[0]["messages"]
        assert isinstance(sent_msgs, list)
        # System folded into first user message; no system role sent.
        assert all(m["role"] != "system" for m in sent_msgs)
        assert sent_msgs[0]["content"][0] == {"type": "text", "text": "Be terse."}
        assert sent_msgs[0]["content"][2] == {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64,AA=="},
        }
        # Gemini extra_content stripped from assistant tool call.
        assert "extra_content" not in sent_msgs[1]["tool_calls"][0]
        assert sent_msgs[2]["role"] == "tool"

        # include_usage_in_stream == "never" omits stream_options even when requested.
        stream_req = NormalizedRequest(
            model="acme/acme-1",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
            include_usage=True,
        )
        _ = [c async for c in adapter.stream_chat_completion(stream_req, "acme-1", _key())]
        assert "stream_options" not in captured[1]

        # Custom retry_after_header + message_only error envelope.
        respx.post("https://api.acme.test/v1/chat/completions").mock(
            return_value=httpx.Response(
                429,
                headers={"X-Custom-Retry": "7"},
                json={"message": "slow down", "code": "rate_capped"},
            )
        )
        with pytest.raises(ProviderRateLimitError) as r_exc:
            await adapter.chat_completion(
                NormalizedRequest(model="acme/acme-1", messages=[{"role": "user", "content": "x"}]),
                "acme-1",
                _key(),
            )
        assert r_exc.value.retry_after == 7.0
        assert r_exc.value.provider_code == "rate_capped"
        assert "slow down" not in str(r_exc.value)
