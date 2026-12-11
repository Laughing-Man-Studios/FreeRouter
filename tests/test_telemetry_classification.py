"""Tests for classify_failure and check_structural_validity.

Covers:
- classify_failure mapping across exception classes.
- check_structural_validity for tools and JSON schema.
"""

from __future__ import annotations

import asyncio

import httpx

from free_router.core.exceptions import (
    ProviderAuthError,
    ProviderDailyQuotaExhaustedError,
    ProviderRateLimitError,
    ProviderServerError,
    ProviderTimeoutError,
    ProviderValidationError,
    RetriesExhaustedError,
)
from free_router.core.normalization import NormalizedResponse, ToolCall
from free_router.core.telemetry import (
    Outcome,
    check_structural_validity,
    classify_completion,
    classify_failure,
    is_empty_completion,
    structured_output_requested,
)


class TestClassifyFailure:
    def test_client_aborted(self) -> None:
        outcome, status = classify_failure(asyncio.CancelledError())
        assert outcome == Outcome.CLIENT_ABORTED
        assert status is None

    def test_timeout(self) -> None:
        outcome, status = classify_failure(ProviderTimeoutError("timeout"))
        assert outcome == Outcome.TIMEOUT
        assert status is None

    def test_rate_limit(self) -> None:
        outcome, status = classify_failure(ProviderRateLimitError("rate limit"))
        assert outcome == Outcome.RATE_LIMITED
        assert status == 429

    def test_daily_quota(self) -> None:
        outcome, status = classify_failure(ProviderDailyQuotaExhaustedError("daily"))
        assert outcome == Outcome.RATE_LIMITED
        assert status == 429

    def test_auth_error(self) -> None:
        outcome, status = classify_failure(ProviderAuthError("auth"))
        assert outcome == Outcome.REQUEST_ERROR
        assert status == 401

    def test_validation_error(self) -> None:
        outcome, status = classify_failure(ProviderValidationError("bad body"))
        assert outcome == Outcome.REQUEST_ERROR
        assert status == 400

    def test_server_error_transport(self) -> None:
        exc = ProviderServerError("reset", failure_kind="transport_error")
        outcome, status = classify_failure(exc)
        assert outcome == Outcome.TRANSPORT_ERROR
        assert status is None

    def test_server_error_transport_via_cause(self) -> None:
        err = ProviderServerError("network")
        err.__cause__ = httpx.ConnectError("refused")
        outcome, status = classify_failure(err)
        assert outcome == Outcome.TRANSPORT_ERROR
        assert status is None

    def test_server_error_invalid_response(self) -> None:
        exc = ProviderServerError("malformed", failure_kind="invalid_response")
        outcome, status = classify_failure(exc)
        assert outcome == Outcome.INVALID_RESPONSE

    def test_server_error_provider_error(self) -> None:
        exc = ProviderServerError("internal server error")
        outcome, status = classify_failure(exc)
        assert outcome == Outcome.PROVIDER_ERROR
        assert status == 502

    def test_unwrapped_retries_exhausted(self) -> None:
        cause = ProviderRateLimitError("429")
        exc = RetriesExhaustedError("exhausted")
        exc.__cause__ = cause
        outcome, status = classify_failure(exc)
        assert outcome == Outcome.RATE_LIMITED
        assert status == 429


class TestCheckStructuralValidity:
    def test_none_response_is_not_judged(self) -> None:
        # A failure with no response has no structure to judge. Recording False
        # here would pollute the diagnostic tool/structured rates with failures
        # that never produced a completion.
        tool_v, struct_v = check_structural_validity(
            None, tool_requested=True, structured_requested=True
        )
        assert tool_v is None
        assert struct_v is None

    def test_empty_argument_string_is_a_valid_no_argument_call(self) -> None:
        tc = ToolCall(id="call_1", function={"name": "ping", "arguments": ""})
        resp = NormalizedResponse(model_used="gemini", tool_calls=[tc])
        tool_v, _ = check_structural_validity(resp, tool_requested=True, structured_requested=False)
        assert tool_v is True

    def test_tool_requested_but_empty_completion_is_invalid(self) -> None:
        resp = NormalizedResponse(model_used="gemini", content="")
        tool_v, _ = check_structural_validity(resp, tool_requested=True, structured_requested=False)
        assert tool_v is False

    def test_text_instead_of_tool_call_is_valid(self) -> None:
        resp = NormalizedResponse(model_used="gemini", content="plain answer")
        tool_v, _ = check_structural_validity(resp, tool_requested=True, structured_requested=False)
        assert tool_v is True

    def test_tool_not_requested(self) -> None:
        resp = NormalizedResponse(content="hello", model_used="gemini")
        tool_v, struct_v = check_structural_validity(
            resp, tool_requested=False, structured_requested=False
        )
        assert tool_v is None
        assert struct_v is None

    def test_tool_valid_json_arguments(self) -> None:
        tc = ToolCall(
            id="call_1",
            function={"name": "get_weather", "arguments": '{"location": "Tokyo"}'},
        )
        resp = NormalizedResponse(model_used="gemini", tool_calls=[tc])
        tool_v, _ = check_structural_validity(resp, tool_requested=True, structured_requested=False)
        assert tool_v is True

    def test_tool_invalid_json_arguments(self) -> None:
        tc = ToolCall(
            id="call_1",
            function={"name": "get_weather", "arguments": '{"location": unclosed'},
        )
        resp = NormalizedResponse(model_used="gemini", tool_calls=[tc])
        tool_v, _ = check_structural_validity(resp, tool_requested=True, structured_requested=False)
        assert tool_v is False

    def test_structured_valid_json(self) -> None:
        resp = NormalizedResponse(content='{"result": 42}', model_used="gemini")
        _, struct_v = check_structural_validity(
            resp, tool_requested=False, structured_requested=True
        )
        assert struct_v is True

    def test_structured_invalid_json(self) -> None:
        resp = NormalizedResponse(content="not json", model_used="gemini")
        _, struct_v = check_structural_validity(
            resp, tool_requested=False, structured_requested=True
        )
        assert struct_v is False

    def test_structured_requested_empty_completion_is_invalid(self) -> None:
        resp = NormalizedResponse(content="", model_used="gemini")
        _, struct_v = check_structural_validity(
            resp, tool_requested=False, structured_requested=True
        )
        assert struct_v is False


class TestStructuredOutputRequested:
    def test_json_object(self) -> None:
        assert structured_output_requested({"type": "json_object"}) is True

    def test_json_schema(self) -> None:
        assert structured_output_requested({"type": "json_schema"}) is True

    def test_plain_text_is_not_structured(self) -> None:
        assert structured_output_requested({"type": "text"}) is False

    def test_absent(self) -> None:
        assert structured_output_requested(None) is False


class TestEmptyCompletion:
    def test_no_content_and_no_tool_calls(self) -> None:
        assert is_empty_completion(NormalizedResponse(model_used="gemini")) is True

    def test_whitespace_only(self) -> None:
        assert is_empty_completion(NormalizedResponse(model_used="gemini", content="  \n")) is True

    def test_tool_call_is_not_empty(self) -> None:
        tc = ToolCall(id="call_1", function={"name": "ping", "arguments": ""})
        resp = NormalizedResponse(model_used="gemini", tool_calls=[tc])
        assert is_empty_completion(resp) is False


class TestClassifyCompletion:
    def test_success(self) -> None:
        resp = NormalizedResponse(model_used="gemini", content="hello")
        outcome, status = classify_completion(
            exc=None, response=resp, tool_requested=False, structured_requested=False
        )
        assert outcome == Outcome.SUCCESS
        assert status == 200

    def test_empty_completion_is_invalid_response(self) -> None:
        resp = NormalizedResponse(model_used="gemini")
        outcome, status = classify_completion(
            exc=None, response=resp, tool_requested=False, structured_requested=False
        )
        assert outcome == Outcome.INVALID_RESPONSE
        assert status == 200

    def test_invalid_tool_arguments_is_invalid_response(self) -> None:
        tc = ToolCall(
            id="call_1",
            function={"name": "get_weather", "arguments": "{not json"},
        )
        resp = NormalizedResponse(model_used="gemini", tool_calls=[tc])
        outcome, _ = classify_completion(
            exc=None, response=resp, tool_requested=True, structured_requested=False
        )
        assert outcome == Outcome.INVALID_RESPONSE

    def test_invalid_json_content_is_invalid_response(self) -> None:
        resp = NormalizedResponse(model_used="gemini", content="not json")
        outcome, _ = classify_completion(
            exc=None, response=resp, tool_requested=False, structured_requested=True
        )
        assert outcome == Outcome.INVALID_RESPONSE

    def test_exception_takes_precedence(self) -> None:
        outcome, status = classify_completion(
            exc=ProviderServerError("boom", http_status=503),
            response=None,
            tool_requested=False,
            structured_requested=False,
        )
        assert outcome == Outcome.PROVIDER_ERROR
        assert status == 503
