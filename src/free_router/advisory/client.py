"""Provider-agnostic decision-model client protocol and Google implementation.

This module is completely isolated from ``free_router.providers`` and chat
adapters. The initial :class:`GoogleDecisionClient` targets the verified
Gemini Decisions API contract (T136): ``POST /v1beta/decisions`` with
``x-goog-api-key`` authentication, one call over one shared input, per-call
timeout, and zero automatic retries.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

import httpx
from pydantic import SecretStr

from free_router.advisory.types import (
    DecisionAuthError,
    DecisionInvalidResponseError,
    DecisionNonFreeTierError,
    DecisionProviderError,
    DecisionQuotaExhaustedError,
    DecisionRequest,
    DecisionResponse,
    DecisionTimeoutError,
    DecisionUsage,
    QuestionAnswer,
)
from free_router.quota.cooldown import parse_retry_after_seconds, parse_retry_delay_seconds

__all__ = [
    "DECISIONS_API_PATH",
    "GOOGLE_DECISIONS_API_BASE",
    "DecisionModelClient",
    "GoogleDecisionClient",
]

GOOGLE_DECISIONS_API_BASE = "https://generativelanguage.googleapis.com"
DECISIONS_API_PATH = "/v1beta/decisions"


@runtime_checkable
class DecisionModelClient(Protocol):
    """Provider-agnostic interface for closed-set decision models."""

    async def evaluate(self, request: DecisionRequest, api_key: SecretStr) -> DecisionResponse:
        """Evaluate all configured questions in one call over one shared input."""
        ...


class GoogleDecisionClient:
    """Google Gemini Decisions API client (``gemini-decision-2`` / ``gemini-decision-1``)."""

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient,
        api_base: str = GOOGLE_DECISIONS_API_BASE,
    ) -> None:
        self._http_client = http_client
        self._api_base = api_base.rstrip("/")

    async def evaluate(self, request: DecisionRequest, api_key: SecretStr) -> DecisionResponse:
        """Send one decision request and validate the full probability response.

        Never retries automatically and never embeds provider response bodies or
        credential material in raised exceptions.
        """
        payload = {
            "model": request.model,
            "input": request.input_text,
            "questions": {
                q.id: {
                    "type": "choice",
                    "instructions": q.prompt,
                    "criteria": {opt: opt for opt in q.options},
                }
                for q in request.questions
            },
        }
        url = f"{self._api_base}{DECISIONS_API_PATH}"
        headers = {
            "x-goog-api-key": api_key.get_secret_value(),
            "content-type": "application/json",
        }
        timeout = httpx.Timeout(request.timeout_seconds)

        try:
            response = await self._http_client.post(
                url,
                json=payload,
                headers=headers,
                timeout=timeout,
            )
        except httpx.TimeoutException as exc:
            raise DecisionTimeoutError("Decision model call timed out.") from exc
        except httpx.HTTPError as exc:
            raise DecisionProviderError("Decision model transport error.") from exc

        if response.status_code != 200:
            self._raise_for_status(response)

        body = _safe_json(response)
        if not isinstance(body, dict):
            raise DecisionInvalidResponseError("Decision model response is not a JSON object.")

        return _parse_response(body, request)

    def _raise_for_status(self, response: httpx.Response) -> None:
        status = response.status_code
        if status in (401, 403):
            raise DecisionAuthError(f"Decision model authentication failed (HTTP {status}).")
        if status == 429:
            retry_after = parse_retry_after_seconds(response.headers)
            if retry_after is None:
                body = _safe_json(response)
                retry_after = parse_retry_delay_seconds(body)
            raise DecisionQuotaExhaustedError(
                "Decision model quota or rate limit exhausted (HTTP 429).",
                retry_after=retry_after,
            )
        raise DecisionProviderError(f"Decision model returned HTTP {status}.")


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _detect_tier_hint(body: Mapping[str, Any]) -> str:
    """Check optional tier/billing metadata fields if a provider emits them."""
    tier = body.get("tier") or body.get("billing_tier")
    if isinstance(tier, str):
        normalized = tier.strip().lower()
        if normalized == "free":
            return "free"
        if normalized in ("paid", "pay_as_you_go", "tier_1", "tier_2", "tier_3", "billed"):
            return "non_free"
    if body.get("is_billed") is True or body.get("paid_tier") is True:
        return "non_free"
    return "unknown"


def _parse_response(body: Mapping[str, Any], request: DecisionRequest) -> DecisionResponse:
    tier_hint = _detect_tier_hint(body)
    if tier_hint == "non_free":
        raise DecisionNonFreeTierError("Decision model response indicated a non-free tier.")

    raw_model = body.get("model")
    if raw_model is None:
        # Google's documented CreateDecisionResponse omits a top-level model field (T136).
        model_version = request.model
    elif isinstance(raw_model, str) and raw_model.strip():
        model_version = raw_model.strip()
    else:
        raise DecisionInvalidResponseError("Decision model response has an invalid model id.")

    raw_answers = body.get("answers")
    if not isinstance(raw_answers, dict):
        raise DecisionInvalidResponseError("Decision model response is missing 'answers'.")

    expected_ids = {q.id for q in request.questions}
    actual_ids = set(raw_answers.keys())
    if actual_ids != expected_ids:
        raise DecisionInvalidResponseError(
            "Decision model response questions do not match the configured question set."
        )

    parsed_answers: list[QuestionAnswer] = []
    for question in request.questions:
        raw_answer = raw_answers.get(question.id)
        if not isinstance(raw_answer, dict):
            raise DecisionInvalidResponseError("Decision model answer entry is invalid.")

        raw_type = raw_answer.get("type")
        if raw_type != "choice":
            raise DecisionInvalidResponseError("Decision model answer type must be 'choice'.")

        raw_confidence = raw_answer.get("confidence")
        if (
            isinstance(raw_confidence, bool)
            or not isinstance(raw_confidence, (int, float))
            or not math.isfinite(float(raw_confidence))
            or not (0.0 <= float(raw_confidence) <= 1.0)
        ):
            raise DecisionInvalidResponseError("Decision model confidence is out of range.")
        confidence = float(raw_confidence)

        raw_probs = raw_answer.get("probabilities")
        if not isinstance(raw_probs, dict) or not raw_probs:
            raise DecisionInvalidResponseError("Decision model probabilities are missing.")

        expected_opts = set(question.options)
        if set(raw_probs.keys()) != expected_opts:
            raise DecisionInvalidResponseError(
                "Decision model probability options do not match the configured question."
            )

        clean_probs: dict[str, float] = {}
        total = 0.0
        for opt in question.options:
            val = raw_probs[opt]
            if (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not math.isfinite(float(val))
                or float(val) < 0.0
            ):
                raise DecisionInvalidResponseError("Decision model probability value is invalid.")
            fval = float(val)
            clean_probs[opt] = fval
            total += fval

        if not math.isfinite(total) or total <= 0.0:
            raise DecisionInvalidResponseError(
                "Decision model probabilities must sum to a positive finite total."
            )

        normalized_probs = {opt: p / total for opt, p in clean_probs.items()}
        raw_choice = raw_answer.get("choice")
        if not isinstance(raw_choice, str) or raw_choice not in expected_opts:
            raise DecisionInvalidResponseError(
                "Decision model selected choice is missing or not in the configured options."
            )
        max_prob = max(normalized_probs.values())
        if normalized_probs[raw_choice] + 1e-6 < max_prob:
            raise DecisionInvalidResponseError(
                "Decision model selected choice is inconsistent with probabilities."
            )
        if abs(confidence - normalized_probs[raw_choice]) > 1e-6:
            raise DecisionInvalidResponseError(
                "Decision model confidence is inconsistent with the winning choice probability."
            )
        parsed_answers.append(
            QuestionAnswer(
                question_id=question.id,
                option_probabilities=normalized_probs,
                confidence=confidence,
            )
        )

    input_tokens: int | None = None
    raw_usage = body.get("usage")
    if isinstance(raw_usage, dict):
        raw_total = raw_usage.get("total_input_tokens")
        if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= 0:
            input_tokens = raw_total

    hint: str = tier_hint
    return DecisionResponse(
        model_version=model_version,
        answers=tuple(parsed_answers),
        usage=DecisionUsage(input_tokens=input_tokens),
        tier_hint="free" if hint == "free" else "unknown",
    )
