"""Isolated decision-model advisory routing package (M8, ADR-0016, ADR-0017)."""

from free_router.advisory.breaker import AdvisoryCircuitBreaker
from free_router.advisory.client import (
    DECISIONS_API_PATH,
    GOOGLE_DECISIONS_API_BASE,
    DecisionModelClient,
    GoogleDecisionClient,
)
from free_router.advisory.keys import AdvisoryKeyPool
from free_router.advisory.resource import (
    AdvisoryUtilityResource,
    advisory_bucket_key,
    advisory_shared_bucket_key,
)
from free_router.advisory.types import (
    AdvisorySkipReason,
    DecisionAuthError,
    DecisionClientError,
    DecisionInvalidResponseError,
    DecisionNonFreeTierError,
    DecisionProviderError,
    DecisionQuestion,
    DecisionQuotaExhaustedError,
    DecisionRequest,
    DecisionResponse,
    DecisionTimeoutError,
    DecisionUsage,
    FallbackTrigger,
    QuestionAnswer,
    UtilityCallResult,
)

__all__ = [
    "AdvisoryCircuitBreaker",
    "AdvisoryKeyPool",
    "AdvisorySkipReason",
    "AdvisoryUtilityResource",
    "DECISIONS_API_PATH",
    "DecisionAuthError",
    "DecisionClientError",
    "DecisionInvalidResponseError",
    "DecisionModelClient",
    "DecisionNonFreeTierError",
    "DecisionProviderError",
    "DecisionQuestion",
    "DecisionQuotaExhaustedError",
    "DecisionRequest",
    "DecisionResponse",
    "DecisionTimeoutError",
    "DecisionUsage",
    "FallbackTrigger",
    "GOOGLE_DECISIONS_API_BASE",
    "GoogleDecisionClient",
    "QuestionAnswer",
    "UtilityCallResult",
    "advisory_bucket_key",
    "advisory_shared_bucket_key",
]
