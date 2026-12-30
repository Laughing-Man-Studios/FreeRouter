"""Generic OpenAI-compatible provider adapter driven by ``ProviderTemplate`` (M7, ADR-0019).

Handles unary chat completions, SSE streaming, tool calls, vision parts,
structured outputs, ``Retry-After`` / custom retry headers, standardized error
classification, optional ``GET {models_path}`` discovery, and code-enforced
conservative pacing via :class:`ProviderPacer`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
from pydantic import ValidationError

from free_router.core.debug_logging import debug_payload
from free_router.core.exceptions import (
    ProviderAuthError,
    ProviderRateLimitError,
    ProviderServerError,
    ProviderTimeoutError,
    ProviderValidationError,
)
from free_router.core.normalization import (
    FinishReason,
    NormalizedChunk,
    NormalizedRequest,
    NormalizedResponse,
    TokenUsage,
    ToolCall,
    ToolCallDelta,
)
from free_router.keys.manager import KeyRef
from free_router.providers.pacing import ProviderPacer, effective_min_interval_ms
from free_router.providers.sse import SSEDecodeError, iter_sse_data, response_lines
from free_router.providers.templates import ProviderQuirks, ProviderTemplate
from free_router.providers.timeout import PROVIDER_TIMEOUT_SECONDS
from free_router.quota.breaker import is_context_length_error
from free_router.quota.cooldown import parse_retry_after_seconds

__all__ = [
    "OpenAICompatibleAdapter",
    "to_openai_compat_request",
    "from_openai_compat_response",
]

logger = logging.getLogger(__name__)

_FINISH_REASON_MAP: dict[str, FinishReason] = {
    "stop": "stop",
    "length": "length",
    "model_length": "length",
    "content_filter": "content_filter",
    "tool_calls": "tool_calls",
}

_RETRYABLE_SERVER_STATUSES = frozenset({502, 503, 504})

_OPENAI_CONTEXT_PHRASES = (
    "maximum context length",
    "context_length_exceeded",
    "please reduce the length",
    "too many tokens",
)


def _timeout_message(header_window: float | None) -> str:
    if header_window is None:
        return "The upstream provider did not respond within the configured read timeout."
    return f"The upstream provider did not respond within {header_window}s."


def _header_value_ci(headers: httpx.Headers, name: str) -> str | None:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


def _parse_retry_after(headers: httpx.Headers, header_name: str) -> float | None:
    value = _header_value_ci(headers, header_name)
    if value is not None:
        parsed = parse_retry_after_seconds({"Retry-After": value})
        if parsed is not None:
            return parsed
    if header_name.lower() != "retry-after":
        return parse_retry_after_seconds(headers)
    return None


def _body_indicates_context_length(raw: bytes) -> bool:
    try:
        decoded: Any = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return False
    if is_context_length_error(decoded) is not None:
        return True
    if not isinstance(decoded, dict):
        return False
    err = decoded.get("error")
    message = ""
    code = ""
    if isinstance(err, dict):
        message = str(err.get("message", "")).lower()
        code = str(err.get("code", "")).lower()
    elif isinstance(err, str):
        message = err.lower()
    else:
        message = str(decoded.get("message", "")).lower()
    combined = f"{code} {message}"
    return any(phrase in combined for phrase in _OPENAI_CONTEXT_PHRASES)


def _extract_provider_code(raw: bytes, variant: str) -> str | None:
    try:
        decoded: Any = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(decoded, dict):
        return None
    if variant == "openai":
        err = decoded.get("error")
        if isinstance(err, dict):
            for key in ("code", "type"):
                val = err.get(key)
                if isinstance(val, str) and val:
                    return val
    for key in ("code", "type"):
        val = decoded.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _content_part_to_openai(part: dict[str, Any]) -> dict[str, Any]:
    if part.get("type") == "text":
        return {"type": "text", "text": part["text"]}
    image = part.get("image_url") if "image_url" in part else part.get("input_image")
    url = image.get("url") if isinstance(image, dict) else image
    if not isinstance(url, str):
        raise ValueError("image part reached OpenAICompatibleAdapter without a data URL.")
    return {"type": "image_url", "image_url": {"url": url}}


def _without_extra_content(tool_call: Any) -> Any:
    if not isinstance(tool_call, dict):
        return tool_call
    return {k: v for k, v in tool_call.items() if k != "extra_content"}


def to_openai_compat_request(
    request: NormalizedRequest,
    provider_model_id: str,
    quirks: ProviderQuirks | None = None,
) -> dict[str, Any]:
    """Translate a :class:`NormalizedRequest` to an OpenAI chat-completions payload."""
    active_quirks = quirks or ProviderQuirks()
    messages: list[dict[str, Any]] = []
    system_buffer: list[str] = []

    for message in request.messages:
        role = message.get("role")
        if role == "system" and not active_quirks.supports_system_role:
            content = message.get("content", "")
            text = content if isinstance(content, str) else str(content)
            if text:
                system_buffer.append(text)
            continue

        if role == "assistant" and "tool_calls" in message:
            messages.append(
                {
                    "role": "assistant",
                    "content": message.get("content"),
                    "tool_calls": [_without_extra_content(tc) for tc in message["tool_calls"]],
                }
            )
        elif role == "tool":
            entry: dict[str, Any] = {
                "role": "tool",
                "content": message.get("content", ""),
            }
            if "tool_call_id" in message:
                entry["tool_call_id"] = message["tool_call_id"]
            if "name" in message:
                entry["name"] = message["name"]
            messages.append(entry)
        else:
            content = message.get("content", "")
            if system_buffer and role == "user":
                prefix = "\n\n".join(system_buffer)
                system_buffer.clear()
                if isinstance(content, list):
                    parts = [{"type": "text", "text": prefix}]
                    parts.extend(_content_part_to_openai(p) for p in content)
                    messages.append({"role": role, "content": parts})
                else:
                    text = content if isinstance(content, str) else str(content)
                    messages.append({"role": role, "content": f"{prefix}\n\n{text}"})
            elif isinstance(content, list):
                messages.append(
                    {"role": role, "content": [_content_part_to_openai(p) for p in content]}
                )
            else:
                if not isinstance(content, str):
                    content = str(content)
                messages.append({"role": role, "content": content})

    if system_buffer:
        messages.insert(0, {"role": "user", "content": "\n\n".join(system_buffer)})

    payload: dict[str, Any] = {
        "model": provider_model_id,
        "messages": messages,
        "stream": False,
    }
    if request.tools:
        payload["tools"] = request.tools
    if request.tool_choice is not None:
        payload["tool_choice"] = request.tool_choice
    if request.response_format is not None:
        payload["response_format"] = request.response_format
    return payload


def _usage_from_raw(raw: dict[str, Any]) -> TokenUsage | None:
    usage = raw.get("usage")
    if not isinstance(usage, dict):
        return None

    def _count(name: str) -> int:
        value = usage.get(name)
        if value is None:
            return 0
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0

    input_tokens = _count("prompt_tokens")
    output_tokens = _count("completion_tokens")
    total = usage.get("total_tokens")
    try:
        total_count = None if total is None else max(0, int(total))
    except (TypeError, ValueError):
        total_count = None

    if input_tokens == 0 and output_tokens == 0 and total_count is None:
        return None
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_count,
    )


def _invalid_response(message: str, *, http_status: int | None = 200) -> ProviderServerError:
    return ProviderServerError(
        message,
        http_status=http_status,
        failure_kind="invalid_response",
    )


def _chunk_from_event(event: dict[str, Any]) -> NormalizedChunk | None:
    delta = ""
    finish_reason: FinishReason | None = None
    tool_call_deltas: list[ToolCallDelta] | None = None

    choices = event.get("choices") or []
    if not isinstance(choices, list):
        raise _invalid_response("The upstream provider returned an unexpected stream chunk shape.")
    if choices:
        choice = choices[0]
        if not isinstance(choice, dict):
            raise _invalid_response(
                "The upstream provider returned an unexpected stream choice shape."
            )
        delta_block = choice.get("delta")
        if isinstance(delta_block, dict):
            content = delta_block.get("content")
            if isinstance(content, str):
                delta = content
            raw_tool_calls = delta_block.get("tool_calls")
            if raw_tool_calls is not None:
                if not isinstance(raw_tool_calls, list):
                    raise _invalid_response(
                        "The upstream provider returned malformed streaming tool calls."
                    )
                parsed_deltas: list[ToolCallDelta] = []
                for idx, tc in enumerate(raw_tool_calls):
                    if not isinstance(tc, dict):
                        raise _invalid_response(
                            "The upstream provider returned a malformed streaming tool call."
                        )
                    tc_index = tc.get("index", idx)
                    if not isinstance(tc_index, int) or isinstance(tc_index, bool):
                        raise _invalid_response(
                            "The upstream provider returned a malformed tool call index."
                        )
                    tc_id = tc.get("id")
                    if tc_id is not None and not isinstance(tc_id, str):
                        raise _invalid_response(
                            "The upstream provider returned a malformed tool call id."
                        )
                    tc_func = tc.get("function")
                    if tc_func is not None:
                        if not isinstance(tc_func, dict) or not all(
                            isinstance(k, str) and isinstance(v, str) for k, v in tc_func.items()
                        ):
                            raise _invalid_response(
                                "The upstream provider returned a malformed tool call function."
                            )
                    try:
                        parsed_deltas.append(
                            ToolCallDelta(index=tc_index, id=tc_id, function=tc_func)
                        )
                    except ValidationError as exc:
                        raise _invalid_response(
                            "The upstream provider returned a malformed streaming tool call."
                        ) from exc
                tool_call_deltas = parsed_deltas
        raw_finish_reason = choice.get("finish_reason")
        if raw_finish_reason:
            finish_reason = _FINISH_REASON_MAP.get(str(raw_finish_reason).lower(), "stop")

    usage = _usage_from_raw(event)
    if not delta and finish_reason is None and usage is None and not tool_call_deltas:
        return None
    try:
        return NormalizedChunk(
            delta=delta,
            finish_reason=finish_reason,
            usage=usage,
            tool_call_deltas=tool_call_deltas,
        )
    except ValidationError as exc:
        raise _invalid_response(
            "The upstream provider returned an unexpected stream chunk shape."
        ) from exc


def from_openai_compat_response(raw: dict[str, Any], provider_model_id: str) -> NormalizedResponse:
    """Translate an OpenAI-compatible JSON completion body to :class:`NormalizedResponse`."""
    choices = raw.get("choices")
    if not isinstance(choices, list) or not choices:
        raise _invalid_response("The upstream provider returned no completion choices.")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise _invalid_response("The upstream provider returned an unexpected response shape.")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise _invalid_response("The upstream provider returned a choice without a message.")

    raw_tool_calls = message.get("tool_calls")
    tool_calls: list[ToolCall] | None = None
    if raw_tool_calls is not None:
        if not isinstance(raw_tool_calls, list):
            raise _invalid_response("The upstream provider returned malformed tool calls.")
        parsed_calls: list[ToolCall] = []
        for tc in raw_tool_calls:
            if not isinstance(tc, dict):
                raise _invalid_response("The upstream provider returned a malformed tool call.")
            tc_id = tc.get("id", "")
            if not isinstance(tc_id, str):
                raise _invalid_response("The upstream provider returned a malformed tool call id.")
            func = tc.get("function")
            if not isinstance(func, dict):
                raise _invalid_response(
                    "The upstream provider returned a tool call without a function object."
                )
            func_name = func.get("name", "")
            func_args = func.get("arguments", "{}")
            if not isinstance(func_name, str) or not isinstance(func_args, str):
                raise _invalid_response(
                    "The upstream provider returned malformed tool call function fields."
                )
            try:
                parsed_calls.append(
                    ToolCall(
                        id=tc_id,
                        type="function",
                        function={"name": func_name, "arguments": func_args},
                    )
                )
            except ValidationError as exc:
                raise _invalid_response(
                    "The upstream provider returned a malformed tool call."
                ) from exc
        tool_calls = parsed_calls

    content = message.get("content")
    if content is not None and not isinstance(content, str):
        content = str(content)
    if content == "" and tool_calls:
        content = None

    finish_reason: FinishReason = _FINISH_REASON_MAP.get(
        str(choice.get("finish_reason", "stop")).lower(), "stop"
    )
    if tool_calls and finish_reason == "stop":
        finish_reason = "tool_calls"

    try:
        return NormalizedResponse(
            content=content,
            model_used=provider_model_id,
            finish_reason=finish_reason,
            usage=_usage_from_raw(raw),
            tool_calls=tool_calls or None,
        )
    except ValidationError as exc:
        raise _invalid_response(
            "The upstream provider returned an unexpected response shape."
        ) from exc


class OpenAICompatibleAdapter:
    """Dispatch chat completions to any OpenAI-compatible provider template."""

    supports_streaming = True

    def __init__(
        self,
        *,
        template: ProviderTemplate,
        http_client: httpx.AsyncClient,
        pacer: ProviderPacer | None = None,
    ) -> None:
        if template.protocol != "openai_compatible" or not template.base_url:
            raise ValueError(
                f"Template '{template.name}' is not a valid openai_compatible template."
            )
        self._template = template
        self._http_client = http_client
        self._pacer = pacer
        self._base_url = template.base_url.rstrip("/")

    @property
    def template(self) -> ProviderTemplate:
        return self._template

    def _headers(self, key: KeyRef, *, accept: str) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {key.secret.get_secret_value()}",
            "Content-Type": "application/json",
            "Accept": accept,
        }
        headers.update(self._template.extra_headers)
        return headers

    async def _pace(self) -> None:
        if self._pacer is None:
            return
        interval = effective_min_interval_ms(self._template.compliance)
        await self._pacer.pace(self._template.name, interval)

    async def list_models(self, key: KeyRef) -> list[str]:
        """Call ``GET {models_path}`` if declared on the template."""
        if not self._template.models_path:
            return []
        await self._pace()
        url = f"{self._base_url}{self._template.models_path}"
        headers = self._headers(key, accept="application/json")
        try:
            async with asyncio.timeout(PROVIDER_TIMEOUT_SECONDS):
                response = await self._http_client.get(url, headers=headers)
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise ProviderTimeoutError(_timeout_message(PROVIDER_TIMEOUT_SECONDS)) from exc
        except httpx.HTTPError as exc:
            raise ProviderServerError(
                "The upstream provider could not be reached.",
                failure_kind="transport_error",
            ) from exc
        if response.status_code >= 400:
            await self._raise_for_status(response)
        try:
            decoded: Any = response.json()
        except ValueError as exc:
            raise _invalid_response(
                "The upstream provider returned an invalid models list.",
                http_status=response.status_code,
            ) from exc
        if not isinstance(decoded, dict) or not isinstance(decoded.get("data"), list):
            raise _invalid_response(
                "The upstream provider returned an invalid models list.",
                http_status=response.status_code,
            )
        models: list[str] = []
        for item in decoded["data"]:
            if not isinstance(item, dict):
                raise _invalid_response(
                    "The upstream provider returned a malformed model entry.",
                    http_status=response.status_code,
                )
            model_id = item.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                raise _invalid_response(
                    "The upstream provider returned a malformed model entry.",
                    http_status=response.status_code,
                )
            models.append(model_id)
        return models

    async def chat_completion(
        self, request: NormalizedRequest, provider_model_id: str, key: KeyRef
    ) -> NormalizedResponse:
        await self._pace()
        url = f"{self._base_url}{self._template.chat_path}"
        headers = self._headers(key, accept="application/json")
        payload = to_openai_compat_request(request, provider_model_id, self._template.quirks)
        debug_payload(
            phase="wire_request",
            provider=self._template.name,
            model=provider_model_id,
            data=payload,
        )
        response = await self._send(url, headers, payload, header_window=None)
        raw = await self._read_body(response)
        debug_payload(
            phase="wire_response",
            provider=self._template.name,
            model=provider_model_id,
            data=raw,
        )
        return from_openai_compat_response(raw, provider_model_id)

    async def stream_chat_completion(
        self, request: NormalizedRequest, provider_model_id: str, key: KeyRef
    ) -> AsyncIterator[NormalizedChunk]:
        await self._pace()
        url = f"{self._base_url}{self._template.chat_path}"
        headers = self._headers(key, accept="text/event-stream")
        payload = to_openai_compat_request(request, provider_model_id, self._template.quirks)
        payload["stream"] = True
        mode = self._template.quirks.include_usage_in_stream
        if mode == "always" or (mode == "when_requested" and request.include_usage):
            payload["stream_options"] = {"include_usage": True}

        debug_payload(
            phase="wire_request",
            provider=self._template.name,
            model=provider_model_id,
            data=payload,
        )
        response = await self._send(url, headers, payload)

        try:
            async for event in iter_sse_data(response_lines(response)):
                chunk = _chunk_from_event(event)
                if chunk is not None:
                    yield chunk
        except SSEDecodeError as exc:
            raise ProviderServerError(
                "The upstream provider returned a stream event that could not be decoded.",
                failure_kind="invalid_response",
            ) from exc
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise ProviderTimeoutError("The upstream provider stream stalled.") from exc
        except httpx.HTTPError as exc:
            raise ProviderServerError(
                "The upstream provider stream failed.",
                failure_kind="transport_error",
            ) from exc

    async def _send(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        *,
        header_window: float | None = PROVIDER_TIMEOUT_SECONDS,
    ) -> httpx.Response:
        try:
            build = self._http_client.build_request("POST", url, json=payload, headers=headers)
            if header_window is None:
                response = await self._http_client.send(build, stream=True)
            else:
                async with asyncio.timeout(header_window):
                    response = await self._http_client.send(build, stream=True)
        except httpx.TimeoutException as exc:
            logger.warning(
                "provider_timeout",
                extra={"event": "provider_timeout", "error_category": "provider_timeout"},
            )
            raise ProviderTimeoutError(_timeout_message(header_window)) from exc
        except httpx.HTTPError as exc:
            logger.warning(
                "provider_transport_error",
                extra={
                    "event": "provider_transport_error",
                    "error_category": "provider_transport_error",
                },
            )
            raise ProviderServerError(
                "The upstream provider could not be reached.",
                failure_kind="transport_error",
            ) from exc
        except TimeoutError as exc:
            logger.warning(
                "provider_timeout",
                extra={"event": "provider_timeout", "error_category": "provider_timeout"},
            )
            raise ProviderTimeoutError(_timeout_message(header_window)) from exc

        try:
            return await self._raise_for_status(response)
        except Exception:
            await response.aclose()
            raise

    async def _read_body(self, response: httpx.Response) -> dict[str, Any]:
        try:
            raw = await response.aread()
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ProviderTimeoutError("Timed out reading the provider response body.") from exc
        finally:
            await response.aclose()

        try:
            decoded: Any = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ProviderServerError(
                "The upstream provider returned a response that could not be decoded.",
                failure_kind="invalid_response",
            ) from exc
        if not isinstance(decoded, dict):
            raise ProviderServerError(
                "The upstream provider returned an unexpected response shape.",
                failure_kind="invalid_response",
            )
        return decoded

    async def _raise_for_status(self, response: httpx.Response) -> httpx.Response:
        status = response.status_code
        if status < 400:
            return response
        try:
            raw = await response.aread()
        except httpx.HTTPError:
            raw = b""
        finally:
            await response.aclose()

        provider_code = _extract_provider_code(raw, self._template.quirks.error_envelope_variant)
        if status == 429:
            retry_after = _parse_retry_after(
                response.headers, self._template.quirks.retry_after_header
            )
            raise ProviderRateLimitError(
                "The upstream provider is rate limiting this key.",
                retry_after=retry_after,
                provider_code=provider_code,
                http_status=status,
            )
        if status in (401, 403):
            raise ProviderAuthError(
                "The upstream provider rejected the API credentials.",
                provider_code=provider_code,
                http_status=status,
            )
        if 400 <= status < 500:
            raise ProviderValidationError(
                f"The upstream provider rejected the request with status {status}.",
                context_length=_body_indicates_context_length(raw),
                provider_code=provider_code,
                http_status=status,
            )
        raise ProviderServerError(
            f"The upstream provider returned status {status}.",
            provider_code=provider_code,
            retryable=status in _RETRYABLE_SERVER_STATUSES,
            http_status=status,
            failure_kind="server_error",
        )
