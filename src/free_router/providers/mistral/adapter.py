"""Mistral provider adapter.

Translates the router's internal normalized models to and from Mistral's
``/v1/chat/completions`` API.

**This adapter is deliberately much thinner than the Google one**, and that is
a finding rather than an oversight. Verified against Mistral's published
OpenAPI spec and API reference (2026-10-08):

- ``system`` is a first-class role *inside* ``messages``
  (``SystemMessage.role`` is ``const "system"``). There is no
  ``systemInstruction`` equivalent, so nothing has to be hoisted out of the
  message list the way Gemini requires. ``to_mistral_request`` is therefore
  close to identity.
- ``finish_reason`` is already ``stop``/``length``, the OpenAI vocabulary, so
  there is no finish-reason mapping table.
- The error envelope is ``{object, message, type, param, code}`` — the same
  shape this router emits — so there is no error-body translation.

**There is deliberately no bad-key-versus-bad-payload heuristic here.** The
Google adapter needs one because Gemini returns ``400 INVALID_ARGUMENT`` with
"API key not valid" for a rejected key, which would otherwise be reported as a
payload error. Mistral documents ``401``/``403`` for authentication and uses a
distinct ``authentication_error`` type, so status alone is sufficient. Copying
Google's heuristic would add a branch that Mistral's error taxonomy can never
reach.

**Only what the boundary admitted is sent.** The normalizer keeps ``model``,
``messages``, ``stream``, ``include_usage``, the tool fields
(``tools``/``tool_choice``), ``response_format``, plus ``tool_calls`` and
``role: "tool"`` messages in the history; ``temperature`` and ``max_tokens``
are stripped at ingress and have no representation here. Mistral accepts those
controls, and ``temperature`` is capped at 1.5 rather than 2.0, but wiring them
up is scope for a later milestone.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx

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
from free_router.providers.sse import SSEDecodeError, iter_sse_data, response_lines
from free_router.providers.timeout import PROVIDER_TIMEOUT_SECONDS
from free_router.quota.breaker import is_context_length_error
from free_router.quota.cooldown import parse_retry_after_seconds

__all__ = [
    "MISTRAL_API_BASE",
    "MISTRAL_CHAT_PATH",
    "PROVIDER_TIMEOUT_SECONDS",
    "MistralAdapter",
]

logger = logging.getLogger(__name__)

MISTRAL_API_BASE = "https://api.mistral.ai"
"""Root of the Mistral REST API."""

MISTRAL_CHAT_PATH = "/v1/chat/completions"
"""Chat completion path. Unlike Google's ``v1beta`` this is unversioned here.

Mistral publishes the endpoint as ``/v1/chat/completions`` and documents no
beta variant for chat completions, so there is nothing to pin.
"""

# Mistral documents these finish reasons: "stop", "length", "model_length",
# "tool_calls", "content_filter". Anything unrecognised falls back to "stop"
# rather than raising: an unknown termination reason is not a reason to fail a
# completion the provider already produced.
_FINISH_REASON_MAP: dict[str, FinishReason] = {
    "stop": "stop",
    "length": "length",
    "model_length": "length",
    "content_filter": "content_filter",
    "tool_calls": "tool_calls",
}


def _timeout_message(header_window: float | None) -> str:
    """Describe which bound the provider exceeded.

    The unary path has no header window, so naming a fixed number would
    misattribute a two-minute wait to a setting that was never applied.
    """
    if header_window is None:
        return "The upstream provider did not respond within the configured read timeout."
    return f"The upstream provider did not respond within {header_window}s."


class MistralAdapter:
    """Dispatch chat completions to the Mistral ``/v1/chat/completions`` API."""

    supports_streaming = True
    """Mistral streams from the same endpoint when the body says ``stream: true``."""

    def __init__(self, *, http_client: httpx.AsyncClient) -> None:
        """Store the shared HTTP client.

        Args:
            http_client: The lifespan-owned ``httpx.AsyncClient`` singleton.
        """
        self._http_client = http_client

    async def chat_completion(
        self, request: NormalizedRequest, provider_model_id: str, key: KeyRef
    ) -> NormalizedResponse:
        """Send one request to Mistral and normalise the reply.

        Args:
            request: The internal normalized request.
            provider_model_id: The Mistral-side model id, e.g.
                ``ministral-3b-2512``, as resolved from configuration.
            key: The credential to dispatch with. The material comes from the key
                pool, not from the environment, so no variable name is handled here.

        Returns:
            The internal normalized response.

        Raises:
            ProviderTimeoutError: If connection or headers exceed the budget.
            ProviderRateLimitError: If Mistral returns 429.
            ProviderAuthError: If Mistral rejects the API key.
            ProviderValidationError: If Mistral rejects the payload.
            ProviderServerError: If Mistral returns 5xx or an unusable body.
        """
        url = f"{MISTRAL_API_BASE}{MISTRAL_CHAT_PATH}"
        headers = {
            # Bearer, per Mistral's documented curl example. The key travels in
            # a header rather than a query parameter so it cannot appear in
            # URLs, proxy logs, or access logs.
            "Authorization": f"Bearer {key.secret.get_secret_value()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload = to_mistral_request(request, provider_model_id)

        # Headers are excluded deliberately: the credential travels in
        # Authorization. Redaction in the debug stream is a backstop for
        # unanticipated cases, not a licence to hand it a header mapping.
        debug_payload(
            phase="wire_request", provider="mistral", model=provider_model_id, data=payload
        )
        # No header window: a unary answer's headers arrive with the answer, so
        # the read timeout is the bound that fits. See ``_send``.
        response = await self._send(url, headers, payload, header_window=None)
        raw = await self._read_body(response)
        debug_payload(phase="wire_response", provider="mistral", model=provider_model_id, data=raw)
        return from_mistral_response(raw, provider_model_id)

    async def stream_chat_completion(
        self, request: NormalizedRequest, provider_model_id: str, key: KeyRef
    ) -> AsyncIterator[NormalizedChunk]:
        """Stream one completion from Mistral's ``/v1/chat/completions``.

        The streamed and unary calls differ only in the body and how the response
        is read, so the payload is built by the same translator and then marked
        as streaming. That keeps the message mapping in one place.

        ``stream_options.include_usage`` is forwarded only when the client asked
        for it. Mistral reports usage in a stream only on request, unlike Gemini
        which always does, so forwarding the flag unconditionally would change
        the provider's payload for a reason the client did not ask for.

        Args:
            request: The internal normalized request.
            provider_model_id: The Mistral-side model id.
            key: The credential to dispatch with.

        Yields:
            One :class:`NormalizedChunk` per Mistral event carrying text, a finish
            reason, or usage.

        Raises:
            ProviderRateLimitError: If Mistral returns 429.
            ProviderAuthError: If Mistral rejects the API key.
            ProviderValidationError: If Mistral rejects the payload.
            ProviderServerError: If Mistral returns 5xx, sends an undecodable
                event, or the connection fails mid-stream.
            ProviderTimeoutError: If connection or headers exceed the budget.
        """
        url = f"{MISTRAL_API_BASE}{MISTRAL_CHAT_PATH}"
        headers = {
            "Authorization": f"Bearer {key.secret.get_secret_value()}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        payload = to_mistral_request(request, provider_model_id)
        payload["stream"] = True
        if request.include_usage:
            payload["stream_options"] = {"include_usage": True}

        # Only the request is logged: a streamed body has no single response to
        # log, and one line per chunk would be one line per token.
        debug_payload(
            phase="wire_request", provider="mistral", model=provider_model_id, data=payload
        )
        response = await self._send(url, headers, payload)

        try:
            async for event in iter_sse_data(response_lines(response)):
                chunk = _chunk_from_mistral(event)
                if chunk is not None:
                    yield chunk
        except SSEDecodeError as exc:
            raise ProviderServerError(
                "The upstream provider returned a stream event that could not be decoded.",
                failure_kind="invalid_response",
            ) from exc
        except (httpx.TimeoutException, TimeoutError) as exc:
            # A mid-stream silence is a timeout, not a server fault: the provider
            # accepted the request and then stopped sending. Classified
            # separately so the pre-delivery status is 504 rather than 502.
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
        """Dispatch, optionally under the strict header-receipt timeout.

        ``header_window=None`` is used by the unary path: a non-streaming
        answer's headers arrive with the answer, so bounding them bounds the
        generation. The read timeout is the bound that fits there. See
        :mod:`free_router.providers.timeout` and the Google adapter, which
        carries the fuller explanation of why one number cannot serve both.

        Raises:
            ProviderTimeoutError: If connection or headers exceed the budget.
            ProviderServerError: If the provider cannot be reached at all.
        """
        try:
            build = self._http_client.build_request("POST", url, json=payload, headers=headers)
            if header_window is None:
                response = await self._http_client.send(build, stream=True)
            else:
                async with asyncio.timeout(header_window):
                    # stream=True returns once response headers arrive, so the
                    # timeout bounds connection + headers only. The body is read
                    # afterwards, outside this window.
                    response = await self._http_client.send(build, stream=True)
        except httpx.TimeoutException as exc:
            # Checked before the broader httpx.HTTPError below, since a timeout
            # is a subclass of it and must map to 504, not 502.
            logger.warning(
                "provider_timeout",
                extra={"event": "provider_timeout", "error_category": "provider_timeout"},
            )
            raise ProviderTimeoutError(_timeout_message(header_window)) from exc
        except httpx.HTTPError as exc:
            # Transport failures (connection refused, DNS, TLS, reset) are
            # raised as exceptions rather than returned as responses, so they
            # bypass status mapping entirely. Uncaught they reach the generic
            # handler and are reported as a router fault, which misattributes a
            # network problem to the router itself.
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
            # asyncio.timeout raises the builtin TimeoutError, which is what the
            # strict header budget trips. It is not an httpx exception, so it
            # needs its own clause.
            logger.warning(
                "provider_timeout",
                extra={"event": "provider_timeout", "error_category": "provider_timeout"},
            )
            raise ProviderTimeoutError(_timeout_message(header_window)) from exc

        try:
            return await _raise_for_status(response)
        except Exception:
            # _raise_for_status closes the stream before raising, so this is
            # only a backstop for an unexpected failure inside it.
            await response.aclose()
            raise

    async def _read_body(self, response: httpx.Response) -> dict[str, Any]:
        """Read and decode the response body outside the header timeout.

        The stream must always be closed, including when a timeout interrupts
        the read, or the pooled connection leaks.

        Raises:
            ProviderTimeoutError: If reading the body times out.
            ProviderServerError: If the body is not a JSON object.
        """
        try:
            raw = await response.aread()
        except TimeoutError as exc:
            raise ProviderTimeoutError("Timed out reading the provider response body.") from exc
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError("Timed out reading the provider response body.") from exc
        finally:
            # Always release the connection, including when a timeout interrupts
            # the read, or the pooled connection leaks.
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


def _content_part_to_mistral(part: dict[str, Any]) -> dict[str, Any]:
    """Translate one content part into the shape Mistral's endpoint accepts.

    Mistral is OpenAI-compatible but narrower here, and measured (T085) is what
    settles it: a text part passes through, and an image is
    ``{"type": "image_url", "image_url": {"url": <data URL>}}``. The boundary
    also admits the Responses spelling (``input_image``), which Mistral rejects
    with a 422 when forwarded verbatim, so both spellings are normalised to the
    one shape Mistral documents.

    Normalization has already refused remote URLs and malformed data URLs, so
    this translates what arrived rather than re-deciding what is acceptable.
    """
    if part.get("type") == "text":
        return {"type": "text", "text": part["text"]}

    image = part.get("image_url") if "image_url" in part else part.get("input_image")
    url = image.get("url") if isinstance(image, dict) else image
    if not isinstance(url, str):
        raise ValueError(
            "image part reached the adapter without a data URL; "
            "normalization should have refused it."
        )
    return {"type": "image_url", "image_url": {"url": url}}


def _without_extra_content(tool_call: Any) -> Any:
    """Drop a provider passthrough key before forwarding a tool call to Mistral.

    ``extra_content`` carries Gemini's thought signature. It means nothing to
    Mistral, and forwarding a field the provider does not define risks a
    rejection for a value it never asked for. It is removed at this adapter's
    edge rather than at the boundary because another adapter still reads it.
    """
    if not isinstance(tool_call, dict):
        return tool_call
    return {key: value for key, value in tool_call.items() if key != "extra_content"}


def to_mistral_request(request: NormalizedRequest, provider_model_id: str) -> dict[str, Any]:
    """Translate a :class:`NormalizedRequest` into a Mistral payload.

    Messages pass through in order with their roles intact, because ``system``
    is a native role here rather than something to be lifted out. Assistant
    tool_calls and role: "tool" result messages pass through intact, except for
    ``extra_content``, which is Gemini-specific and meaningless here.
    The only other substitution is the model: the router's external
    ``provider/model`` id is replaced by the provider-native id resolved from
    configuration.

    Args:
        request: The internal normalized request.
        provider_model_id: The Mistral-side model id.

    Returns:
        A JSON-ready ``chat.completions`` body.
    """
    messages: list[dict[str, Any]] = []
    for message in request.messages:
        role = message.get("role")
        if role == "assistant" and "tool_calls" in message:
            entry: dict[str, Any] = {
                "role": "assistant",
                "content": message.get("content"),
                "tool_calls": [
                    _without_extra_content(tool_call) for tool_call in message["tool_calls"]
                ],
            }
            messages.append(entry)
        elif role == "tool":
            entry = {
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
            if isinstance(content, list):
                parts = [_content_part_to_mistral(part) for part in content]
                messages.append({"role": role, "content": parts})
            else:
                if not isinstance(content, str):
                    content = str(content)
                messages.append({"role": role, "content": content})

    # stream=False is explicit rather than omitted. The response is read with
    # aread() outside the header timeout, which requires a complete body, and
    # relying on Mistral's default would make that an implicit coupling.
    payload: dict[str, Any] = {"model": provider_model_id, "messages": messages, "stream": False}
    if request.tools:
        payload["tools"] = request.tools
    if request.tool_choice is not None:
        payload["tool_choice"] = request.tool_choice
    if request.response_format is not None:
        payload["response_format"] = request.response_format
    return payload


def _chunk_from_mistral(event: dict[str, Any]) -> NormalizedChunk | None:
    """Translate one Mistral stream event, or drop it if it carries nothing.

    Mistral's chunks are already OpenAI-shaped, so the translation is mostly
    reading the first choice's ``delta.content`` and any ``delta.tool_calls``.
    The role arrives on the first chunk and is deliberately **discarded**:
    emitting it is the writer's job, so that the role delta appears exactly
    once regardless of what a provider does.

    A usage-only event has an empty ``choices`` array, which is why the choice
    handling is guarded rather than indexed.

    Args:
        event: One decoded ``data:`` payload.

    Returns:
        The normalized chunk, or ``None`` if the event carries nothing usable.
    """
    delta = ""
    finish_reason: FinishReason | None = None
    tool_call_deltas: list[ToolCallDelta] | None = None

    choices = event.get("choices") or []
    if choices and isinstance(choices[0], dict):
        choice = choices[0]
        delta_block = choice.get("delta")
        if isinstance(delta_block, dict):
            content = delta_block.get("content")
            if isinstance(content, str):
                delta = content
            raw_tool_calls = delta_block.get("tool_calls")
            if isinstance(raw_tool_calls, list):
                tool_call_deltas = [
                    ToolCallDelta(
                        index=tc.get("index", idx),
                        id=tc.get("id"),
                        function=tc.get("function"),
                    )
                    for idx, tc in enumerate(raw_tool_calls)
                    if isinstance(tc, dict)
                ]
        raw_finish_reason = choice.get("finish_reason")
        if raw_finish_reason:
            finish_reason = _FINISH_REASON_MAP.get(str(raw_finish_reason).lower(), "stop")

    usage = _usage_from_mistral(event)
    if not delta and finish_reason is None and usage is None and not tool_call_deltas:
        return None
    return NormalizedChunk(
        delta=delta,
        finish_reason=finish_reason,
        usage=usage,
        tool_call_deltas=tool_call_deltas,
    )


def _usage_from_mistral(raw: dict[str, Any]) -> TokenUsage | None:
    """Translate Mistral's ``usage`` block into token counts.

    Mistral reports the counts as numbers, unlike Gemini's strings.

    Returns ``None`` when the body carries no usage at all, which leaves the
    reservation's estimate standing rather than releasing capacity that may
    well have been used.
    """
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


def from_mistral_response(raw: dict[str, Any], provider_model_id: str) -> NormalizedResponse:
    """Translate a Mistral response into a :class:`NormalizedResponse`.

    Args:
        raw: The decoded ``chat.completions`` body.
        provider_model_id: The model that served the request.

    Returns:
        The internal normalized response.

    Raises:
        ProviderServerError: If the response carries no choices, or the first
            choice has no message. Raising an explicit error avoids an opaque
            ``IndexError`` or ``TypeError`` becoming a 500.
    """
    choices = raw.get("choices") or []
    if not choices:
        raise ProviderServerError(
            "The upstream provider returned no completion choices.",
            http_status=200,
            failure_kind="invalid_response",
        )

    choice = choices[0]
    if not isinstance(choice, dict):
        raise ProviderServerError(
            "The upstream provider returned an unexpected response shape.",
            http_status=200,
            failure_kind="invalid_response",
        )

    message = choice.get("message")
    if not isinstance(message, dict):
        raise ProviderServerError(
            "The upstream provider returned a choice without a message.",
            http_status=200,
            failure_kind="invalid_response",
        )

    raw_tool_calls = message.get("tool_calls")
    tool_calls: list[ToolCall] | None = None
    if isinstance(raw_tool_calls, list):
        tool_calls = [
            ToolCall(
                id=tc.get("id", ""),
                type="function",
                function={
                    "name": tc.get("function", {}).get("name", ""),
                    "arguments": tc.get("function", {}).get("arguments", "{}"),
                },
            )
            for tc in raw_tool_calls
            if isinstance(tc, dict)
        ]

    content = message.get("content")
    if content is not None and not isinstance(content, str):
        content = str(content)
    # Mistral sometimes sends content: "" when returning a tool call; normalise to
    # None so that Scenario 10 ("content is null") is satisfied for both providers.
    if content == "" and tool_calls:
        content = None

    finish_reason: FinishReason = _FINISH_REASON_MAP.get(
        str(choice.get("finish_reason", "stop")).lower(), "stop"
    )
    if tool_calls and finish_reason == "stop":
        # A tool-call turn can arrive with "stop". OpenAI clients branch on the
        # finish reason to decide whether to run the call, so the two are kept
        # distinct here as they already are on the streaming path.
        finish_reason = "tool_calls"

    return NormalizedResponse(
        content=content,
        model_used=provider_model_id,
        finish_reason=finish_reason,
        usage=_usage_from_mistral(raw),
        tool_calls=tool_calls or None,
    )


def body_indicates_context_length_error(raw: bytes) -> bool:
    """True when a ``400`` body is a context-length refusal rather than a bad payload.

    CONSTITUTION §8.2 requires a context-length refusal to degrade the model for
    large-context requests rather than be retried, and the classification must
    happen where the body is read, because the exception path discards it.

    **Mistral's wording has not been observed.** Unlike Google, no observed
    Mistral message is matched, so this currently returns False for every
    response. It is present so the two adapters offer the same seam, and so
    recording a real Mistral shape later is a one-line change rather than a
    restructuring. Aware of the risk of a function that always returns False: it
    fails *open*, so the breaker simply never trips and behaviour matches M0.
    """
    try:
        decoded: Any = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return False
    return is_context_length_error(decoded) is not None


async def _raise_for_status(response: httpx.Response) -> httpx.Response:
    """Translate a provider status code into the matching router exception.

    The response body is never echoed into the error message: it can contain a
    reflected prompt, and this project never logs prompt text. It is parsed only
    for ``provider_code`` -- Mistral's own ``invalid_api_key`` and friends --
    so a client can tell a credential problem from a payload problem without
    reading prose (A4 item 1).

    The stream is always closed before raising, otherwise the pooled connection
    leaks on every provider error.

    Returns:
        The response, when its status is a success.

    Raises:
        ProviderRateLimitError: On 429.
        ProviderAuthError: On 401/403.
        ProviderValidationError: On other 4xx, including 422.
        ProviderServerError: On 5xx.
    """
    status = response.status_code
    if status < 400:
        return response

    try:
        # An async stream requires aread(); response.read() is sync-only and
        # raises "Attempted to call a sync iterator on an async stream".
        # The bytes are kept so the 4xx branch can classify them. They are never
        # propagated into an error message -- the body can echo prompt content
        # (CONSTITUTION 9.1).
        raw = await response.aread()
    except httpx.HTTPError:
        raw = b""
    finally:
        await response.aclose()

    provider_code = _mistral_provider_code(raw)

    if status == 429:
        # Mistral's hint is a standard ``Retry-After`` header; it does not put a
        # delay in the body. Used where present, per A4 item 4.
        raise ProviderRateLimitError(
            "The upstream provider is rate limiting this key.",
            retry_after=parse_retry_after_seconds(response.headers),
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
        # 422 is included here: Mistral's OpenAPI spec documents it as a
        # FastAPI-shaped validation error ({detail: [...]}) rather than the
        # documented {object, message, type, param, code} envelope, so
        # ``provider_code`` is simply absent for it.
        raise ProviderValidationError(
            f"The upstream provider rejected the request with status {status}.",
            context_length=body_indicates_context_length_error(raw),
            provider_code=provider_code,
            http_status=status,
        )
    # Mistral supplies no in-body retryable signal, so the status is the signal:
    # 502/503/504 mean "busy", 500 means the service is broken and a retry will
    # reproduce it (A4 item 3).
    raise ProviderServerError(
        f"The upstream provider returned status {status}.",
        provider_code=provider_code,
        retryable=status in _RETRYABLE_SERVER_STATUSES,
        http_status=status,
        failure_kind="server_error",
    )


_RETRYABLE_SERVER_STATUSES = frozenset({502, 503, 504})
"""HTTP 5xx statuses that mean "busy", not "broken"."""


def _mistral_provider_code(raw: bytes) -> str | None:
    """Read Mistral's error ``code``, e.g. ``invalid_api_key``.

    Falls back to ``type`` because the envelope documents both and older
    responses populate only the latter. Never returns the ``message``.
    """
    try:
        decoded: Any = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(decoded, dict):
        return None
    for key in ("code", "type"):
        value = decoded.get(key)
        if isinstance(value, str) and value:
            return value
    return None
