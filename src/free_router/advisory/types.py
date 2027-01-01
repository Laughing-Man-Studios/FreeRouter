"""Provider-agnostic DTOs and safe typed failures for the advisory client.

All exceptions carry a safe :class:`AdvisorySkipReason` and deliberately omit
provider response bodies, prompt excerpts, and credential material
(CONSTITUTION §9.1, ADR-0017).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from free_router.core.config import validate_question_options

__all__ = [
    "AdvisorySkipReason",
    "DecisionAuthError",
    "DecisionClientError",
    "DecisionInvalidResponseError",
    "DecisionNonFreeTierError",
    "DecisionProviderError",
    "DecisionQuestion",
    "DecisionQuotaExhaustedError",
    "DecisionRequest",
    "DecisionResponse",
    "DecisionTimeoutError",
    "DecisionUsage",
    "FallbackTrigger",
    "QuestionAnswer",
    "UtilityCallResult",
]


class AdvisorySkipReason(StrEnum):
    """Safe machine-readable skip reasons for the advisory utility resource."""

    QUOTA_EXHAUSTED = "quota_exhausted"
    COOLDOWN = "cooldown"
    BREAKER_OPEN = "breaker_open"
    TIMEOUT = "timeout"
    PROVIDER_ERROR = "provider_error"
    INVALID_RESPONSE = "invalid_response"
    AUTH_ERROR = "auth_error"
    NON_FREE_TIER = "non_free_tier"
    NO_CREDENTIALS = "no_credentials"
    FALLBACK_DISABLED = "fallback_disabled"
    # Batch 2 (spec §§ 5–6)
    CLIENT_DISABLED = "client_disabled"
    NO_USER_TEXT = "no_user_text"
    INPUT_TOO_LARGE = "input_too_large"
    # Batch 3 (spec § 10)
    SINGLE_CANDIDATE = "single_candidate"


class FallbackTrigger(StrEnum):
    """Safe reason codes explaining why the quota-only fallback model was tried."""

    PRIMARY_QUOTA_GATE = "primary_quota_exhausted_local"
    PRIMARY_QUOTA_ERROR = "primary_quota_exhausted_error"


class DecisionQuestion(BaseModel):
    """One closed-set question submitted to a decision model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64)
    prompt: str = Field(min_length=1, max_length=512)
    options: tuple[str, ...] = Field(min_length=2, max_length=255)

    @field_validator("options")
    @classmethod
    def _validate_options(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(validate_question_options(value))


class DecisionRequest(BaseModel):
    """One single-call decision request over a shared minimized input."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str = Field(min_length=1)
    input_text: str = Field(min_length=1)
    questions: tuple[DecisionQuestion, ...] = Field(min_length=1, max_length=1000)
    timeout_seconds: float = Field(gt=0, allow_inf_nan=False)


class QuestionAnswer(BaseModel):
    """Normalized probability distribution and confidence for one question."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    question_id: str
    option_probabilities: dict[str, float]
    confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)


class DecisionUsage(BaseModel):
    """Token consumption reported by a decision model (zero output tokens)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_tokens: int | None = None


class DecisionResponse(BaseModel):
    """Validated response returned by a :class:`DecisionModelClient`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_version: str = Field(min_length=1)
    answers: tuple[QuestionAnswer, ...]
    usage: DecisionUsage = Field(default_factory=DecisionUsage)
    tier_hint: Literal["free", "non_free", "unknown"] = "unknown"


class UtilityCallResult(BaseModel):
    """Content-free outcome returned by :class:`AdvisoryUtilityResource`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: bool
    response: DecisionResponse | None = None
    skip_reason: AdvisorySkipReason | None = None
    model_used: str | None = None
    quota_fallback_used: bool = False
    fallback_trigger: FallbackTrigger | None = None
    latency_ms: float = 0.0
    tier_latched: bool = False
    breaker_opened: bool = False


class DecisionClientError(Exception):
    """Base class for safe typed decision-model client failures."""

    skip_reason: AdvisorySkipReason = AdvisorySkipReason.PROVIDER_ERROR

    def __init__(
        self,
        message: str,
        *,
        skip_reason: AdvisorySkipReason | None = None,
    ) -> None:
        super().__init__(message)
        if skip_reason is not None:
            self.skip_reason = skip_reason


class DecisionQuotaExhaustedError(DecisionClientError):
    """Typed quota/rate-limit failure eligible for single-attempt fallback."""

    skip_reason = AdvisorySkipReason.QUOTA_EXHAUSTED

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message, skip_reason=AdvisorySkipReason.QUOTA_EXHAUSTED)
        self.retry_after = retry_after


class DecisionTimeoutError(DecisionClientError):
    """Decision-model call exceeded its per-call timeout."""

    skip_reason = AdvisorySkipReason.TIMEOUT


class DecisionAuthError(DecisionClientError):
    """Decision-model credential was rejected (suspends that alias)."""

    skip_reason = AdvisorySkipReason.AUTH_ERROR


class DecisionInvalidResponseError(DecisionClientError):
    """Decision-model response was missing, malformed, or out of range."""

    skip_reason = AdvisorySkipReason.INVALID_RESPONSE


class DecisionNonFreeTierError(DecisionClientError):
    """Response metadata indicated a non-free or paid tier (latches stage off)."""

    skip_reason = AdvisorySkipReason.NON_FREE_TIER


class DecisionProviderError(DecisionClientError):
    """Non-quota transport or upstream error from the decision model."""

    skip_reason = AdvisorySkipReason.PROVIDER_ERROR
