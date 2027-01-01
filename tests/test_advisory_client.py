"""Hermetic unit tests for GoogleDecisionClient using httpx.MockTransport."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from free_router.advisory import (
    DECISIONS_API_PATH,
    DecisionAuthError,
    DecisionInvalidResponseError,
    DecisionNonFreeTierError,
    DecisionProviderError,
    DecisionQuestion,
    DecisionQuotaExhaustedError,
    DecisionRequest,
    DecisionTimeoutError,
    GoogleDecisionClient,
)


def _sample_request(model: str = "gemini-decision-2") -> DecisionRequest:
    return DecisionRequest(
        model=model,
        input_text="Summarize this note briefly.",
        questions=(
            DecisionQuestion(
                id="task_type",
                prompt="Classify task.",
                options=("coding", "other"),
            ),
            DecisionQuestion(
                id="deep_reasoning_needed",
                prompt="Deep reasoning?",
                options=("no", "yes"),
            ),
        ),
        timeout_seconds=1.0,
    )


def _valid_body() -> dict[str, Any]:
    return {
        "model": "gemini-decision-2",
        "answers": {
            "task_type": {
                "type": "choice",
                "choice": "other",
                "probabilities": {"coding": 0.2, "other": 0.8},
                "confidence": 0.8,
            },
            "deep_reasoning_needed": {
                "type": "choice",
                "choice": "no",
                "probabilities": {"no": 9.0, "yes": 1.0},  # normalized to 0.9 / 0.1
                "confidence": 0.9,
            },
        },
        "usage": {"total_input_tokens": 42},
    }


async def test_single_call_request_shape_and_normalization() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_valid_body())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = GoogleDecisionClient(http_client=http)
        resp = await client.evaluate(_sample_request(), SecretStr("adv-secret-123"))

    assert len(captured) == 1
    req = captured[0]
    assert req.url.path == DECISIONS_API_PATH
    assert req.headers["x-goog-api-key"] == "adv-secret-123"
    sent = json.loads(req.content)
    assert sent["model"] == "gemini-decision-2"
    assert sent["input"] == "Summarize this note briefly."
    assert set(sent["questions"].keys()) == {"task_type", "deep_reasoning_needed"}

    assert resp.model_version == "gemini-decision-2"
    assert resp.usage.input_tokens == 42
    by_id = {a.question_id: a for a in resp.answers}
    assert by_id["deep_reasoning_needed"].option_probabilities["no"] == pytest.approx(0.9)
    assert by_id["deep_reasoning_needed"].option_probabilities["yes"] == pytest.approx(0.1)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda b: b["answers"].pop("task_type"),
        lambda b: b["answers"].__setitem__(
            "extra", {"probabilities": {"a": 1.0}, "confidence": 1.0}
        ),
        lambda b: b["answers"]["task_type"].__setitem__("confidence", 1.5),
        lambda b: b["answers"]["task_type"].__setitem__("probabilities", {"coding": 0, "other": 0}),
        lambda b: b["answers"]["task_type"].__setitem__(
            "probabilities", {"coding": -0.1, "other": 1.1}
        ),
        lambda b: b["answers"]["task_type"].pop("type"),
        lambda b: b["answers"]["task_type"].pop("choice"),
        lambda b: b["answers"]["task_type"].__setitem__("confidence", 0.2),
        lambda b: b["answers"]["task_type"].__setitem__("type", "noul"),
        lambda b: b["answers"]["task_type"].__setitem__("choice", "unknown_option"),
        lambda b: b["answers"]["task_type"].__setitem__("choice", "coding"),
    ],
)
async def test_invalid_responses_fail_safely_without_body_leak(mutator: Any) -> None:
    body = _valid_body()
    body["sentinel"] = "LEAK-SENTINEL-BODY"
    mutator(body)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = GoogleDecisionClient(http_client=http)
        with pytest.raises(DecisionInvalidResponseError) as exc_info:
            await client.evaluate(_sample_request(), SecretStr("adv-secret-xyz"))
    assert "LEAK-SENTINEL-BODY" not in str(exc_info.value)
    assert "adv-secret-xyz" not in str(exc_info.value)


async def test_status_and_timeout_error_mapping_no_retry() -> None:
    calls = 0

    def quota_handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "12"}, text="RAW-PROVIDER-SENTINEL")

    async with httpx.AsyncClient(transport=httpx.MockTransport(quota_handler)) as http:
        client = GoogleDecisionClient(http_client=http)
        with pytest.raises(DecisionQuotaExhaustedError) as exc_info:
            await client.evaluate(_sample_request(), SecretStr("key"))
    assert calls == 1
    assert exc_info.value.retry_after == 12.0
    assert "RAW-PROVIDER-SENTINEL" not in str(exc_info.value)

    async def timeout_handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as http:
        client = GoogleDecisionClient(http_client=http)
        with pytest.raises(DecisionTimeoutError):
            await client.evaluate(_sample_request(), SecretStr("key"))

    def auth_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="BAD-KEY-SENTINEL")

    async with httpx.AsyncClient(transport=httpx.MockTransport(auth_handler)) as http:
        client = GoogleDecisionClient(http_client=http)
        with pytest.raises(DecisionAuthError) as exc_auth:
            await client.evaluate(_sample_request(), SecretStr("key"))
    assert "BAD-KEY-SENTINEL" not in str(exc_auth.value)

    def server_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="SERVER-SENTINEL")

    async with httpx.AsyncClient(transport=httpx.MockTransport(server_handler)) as http:
        client = GoogleDecisionClient(http_client=http)
        with pytest.raises(DecisionProviderError) as exc_srv:
            await client.evaluate(_sample_request(), SecretStr("key"))
    assert "SERVER-SENTINEL" not in str(exc_srv.value)


async def test_non_free_tier_indication_raises() -> None:
    body = _valid_body()
    body["tier"] = "paid"

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = GoogleDecisionClient(http_client=http)
        with pytest.raises(DecisionNonFreeTierError):
            await client.evaluate(_sample_request(), SecretStr("key"))
