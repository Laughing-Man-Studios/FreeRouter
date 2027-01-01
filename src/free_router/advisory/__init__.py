"""Isolated decision-model advisory routing package (M8, ADR-0016, ADR-0017)."""

from free_router.advisory.breaker import AdvisoryCircuitBreaker
from free_router.advisory.cache import (
    AdvisorySignalCache,
    CachedSignalEntry,
    compute_cache_key,
)
from free_router.advisory.client import (
    DECISIONS_API_PATH,
    GOOGLE_DECISIONS_API_BASE,
    DecisionModelClient,
    GoogleDecisionClient,
)
from free_router.advisory.client_policy import (
    CLIENT_ID_HEADER,
    UNIDENTIFIED_CLIENT_ID,
    ClientPolicyResult,
    check_client_policy,
    resolve_client_id,
)
from free_router.advisory.keys import AdvisoryKeyPool
from free_router.advisory.minimization import (
    MinimizationResult,
    MinimizedExcerpt,
    MinimizedInputSource,
    build_excerpt,
    extract_minimized_input,
    select_excerpt_source,
)
from free_router.advisory.pipeline import (
    AdvisoryInputPipeline,
    PreparedAdvisoryResult,
    to_decision_questions,
)
from free_router.advisory.resource import (
    AdvisoryUtilityResource,
    advisory_bucket_key,
    advisory_shared_bucket_key,
)
from free_router.advisory.scoring import (
    AdvisoryDecisionRecord,
    AdvisoryQuestionRecord,
    AdvisoryScoreAdjustment,
    AdvisoryScoringResult,
    AdvisoryWeightAdjustments,
    apply_advisory_scoring,
    compute_v1_weight_adjustments,
    cost_component,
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
    "AdvisoryDecisionRecord",
    "AdvisoryInputPipeline",
    "AdvisoryKeyPool",
    "AdvisoryQuestionRecord",
    "AdvisoryScoreAdjustment",
    "AdvisoryScoringResult",
    "AdvisorySignalCache",
    "AdvisorySkipReason",
    "AdvisoryUtilityResource",
    "AdvisoryWeightAdjustments",
    "CLIENT_ID_HEADER",
    "CachedSignalEntry",
    "ClientPolicyResult",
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
    "MinimizationResult",
    "MinimizedExcerpt",
    "MinimizedInputSource",
    "PreparedAdvisoryResult",
    "QuestionAnswer",
    "UNIDENTIFIED_CLIENT_ID",
    "UtilityCallResult",
    "advisory_bucket_key",
    "advisory_shared_bucket_key",
    "apply_advisory_scoring",
    "build_excerpt",
    "check_client_policy",
    "compute_cache_key",
    "compute_v1_weight_adjustments",
    "cost_component",
    "extract_minimized_input",
    "resolve_client_id",
    "select_excerpt_source",
    "to_decision_questions",
]
