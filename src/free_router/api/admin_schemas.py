"""Strict request and response schemas for the Admin API (Issue #29)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from free_router.core.config import Capabilities, RoutingPrior, RoutingWeights
from free_router.quota.dimensions import QuotaDimension
from free_router.storage.models import AuditOutcome, ModelMetricsAggregate

__all__ = [
    "AdminErrorDetail",
    "AdminErrorResponse",
    "AdminHealthResponse",
    "AdminStatsResponse",
    "AdminStatusResponse",
    "AuditEventResponse",
    "AuditListResponse",
    "AuditPruneRequest",
    "AuditPruneResponse",
    "CapabilitiesUpdateRequest",
    "CooldownPolicyUpdateRequest",
    "DecisionDetailResponse",
    "DecisionListResponse",
    "DecisionSummaryResponse",
    "HealthCheckReportResponse",
    "HealthCheckRequest",
    "HealthCheckStageResponse",
    "KeyRingRotateRequest",
    "KeyRingRotateResponse",
    "KeyRingStatusResponse",
    "ModelAdminResponse",
    "ModelCooldownUpdateRequest",
    "ModelQuotaUpdateRequest",
    "ModelUpsertRequest",
    "ProviderDetailResponse",
    "ProviderKeyCreateRequest",
    "ProviderKeyMetadataResponse",
    "ProviderKeyRotateSecretRequest",
    "ProviderKeyStatusRequest",
    "ProviderRegisterRequest",
    "ProviderSummaryResponse",
    "ProviderTemplateDetailResponse",
    "ProviderTemplateListResponse",
    "ProviderTemplateSummaryResponse",
    "ProviderUpdateRequest",
    "QuotaPolicyUpdateRequest",
    "RoutingFallbacksResponse",
    "RoutingFallbacksUpdateRequest",
    "RoutingPreviewRequest",
    "RoutingPreviewRequirements",
    "RoutingPreviewResponse",
    "RoutingWeightsResponse",
    "RoutingWeightsUpdateRequest",
]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Response(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AdminErrorDetail(_Response):
    code: str
    message: str
    request_id: str


class AdminErrorResponse(_Response):
    error: AdminErrorDetail


class ProviderSummaryResponse(_Response):
    provider: str
    enabled: bool
    key_cap: int | None
    models: list[str]
    key_aliases: list[str]
    managed_key_count: int
    revision: int | None = None
    origin: Literal["builtin", "template"] = "builtin"
    template_status: str | None = None
    pooling_policy: str | None = None
    health_check: dict[str, Any] | None = None


class ProviderDetailResponse(ProviderSummaryResponse):
    pass


class ProviderRegisterRequest(_Request):
    template: str
    expected_revision: int | None = None


class ProviderTemplateSummaryResponse(_Response):
    name: str
    display_name: str
    protocol: str
    status: str
    base_url: str | None = None
    pooling_policy: str
    registrable: bool
    registered: bool
    enabled: bool | None = None


class ProviderTemplateListResponse(_Response):
    templates: list[ProviderTemplateSummaryResponse]
    revision: int


class ProviderTemplateDetailResponse(_Response):
    name: str
    display_name: str
    protocol: str
    base_url: str | None = None
    chat_path: str
    models_path: str | None = None
    auth_scheme: str
    extra_headers: dict[str, str]
    quirks: dict[str, Any]
    compliance: dict[str, Any]
    default_capabilities: dict[str, Any] | None = None
    default_quota: list[dict[str, Any]]
    suggested_models: list[dict[str, Any]]
    status: str
    registrable: bool
    registered: bool
    enabled: bool | None = None
    revision: int


class HealthCheckRequest(_Request):
    model_id: str | None = None
    key_alias: str | None = None
    check_models_list: bool = False
    check_completion: bool = True
    check_streaming: bool = False
    check_tools: bool = False
    bypass_cooldown: bool = False


class HealthCheckStageResponse(_Response):
    name: str
    status: Literal["pass", "fail", "warn", "skipped"]
    latency_ms: float | None = None
    error_category: str | None = None
    retry_after_seconds: float | None = None


class HealthCheckReportResponse(_Response):
    provider: str
    model_id: str | None = None
    key_alias: str | None = None
    checked_at: str
    overall_status: Literal["pass", "fail", "warn"]
    gating_eligible: bool
    quota_spent_free_tier: bool
    stages: list[HealthCheckStageResponse]


class ProviderUpdateRequest(_Request):
    enabled: bool
    expected_revision: int | None = None


class ProviderKeyCreateRequest(_Request):
    alias: str
    api_key: SecretStr
    enabled: bool = True
    expected_revision: int | None = None


class ProviderKeyRotateSecretRequest(_Request):
    api_key: SecretStr
    enabled: bool | None = None
    expected_revision: int | None = None


class ProviderKeyStatusRequest(_Request):
    enabled: bool
    expected_revision: int | None = None


class ProviderKeyMetadataResponse(_Response):
    provider: str
    alias: str
    source: Literal["managed", "environment", "managed_overriding_env"]
    enabled: bool
    schema_version: int | None = None
    key_version_id: str | None = None
    revision: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class KeyRingStatusResponse(_Response):
    active_version: str | None
    configured_versions: list[str]
    version_counts: dict[str, int]
    retirable_versions: list[str]


class KeyRingRotateRequest(_Request):
    source_version_id: str | None = None
    expected_revision: int | None = None


class KeyRingRotateResponse(_Response):
    active_version_id: str
    rotated_count: int
    new_revision: int
    rotated_keys: list[tuple[str, str]]


class ModelUpsertRequest(_Request):
    id: str
    provider: str
    provider_id: str
    capabilities: Capabilities
    routing: RoutingPrior | None = None
    fallback_models: list[str] = Field(default_factory=list)
    cooldown_seconds: float = 60.0
    quota: list[QuotaDimension] = Field(default_factory=list)
    key_aliases: list[str] = Field(default_factory=lambda: ["primary"])
    expected_revision: int | None = None


class CapabilitiesUpdateRequest(_Request):
    capabilities: Capabilities
    expected_revision: int | None = None


class ModelAdminResponse(_Response):
    id: str
    provider: str
    provider_id: str
    capabilities: dict[str, Any]
    routing: dict[str, Any] | None = None
    fallback_models: list[str] = Field(default_factory=list)
    cooldown_seconds: float
    quota: list[dict[str, Any]] = Field(default_factory=list)
    key_aliases: list[str] = Field(default_factory=list)
    managed: bool
    revision: int | None = None


class QuotaPolicyUpdateRequest(_Request):
    estimation_safety_margin: float
    output_token_assumption: int
    expected_revision: int | None = None


class ModelQuotaUpdateRequest(_Request):
    quota: list[QuotaDimension]
    expected_revision: int | None = None


class CooldownPolicyUpdateRequest(_Request):
    max_cooldown_seconds: float
    expected_revision: int | None = None


class ModelCooldownUpdateRequest(_Request):
    cooldown_seconds: float
    expected_revision: int | None = None


class RoutingWeightsResponse(_Response):
    revision: int
    enabled: bool = True
    weights: dict[str, float] | None = None
    latency_ceiling_ms: int | None = None


class RoutingWeightsUpdateRequest(_Request):
    weights: RoutingWeights
    latency_ceiling_ms: int | None = None
    expected_revision: int | None = None


class RoutingFallbacksResponse(_Response):
    revision: int
    fallbacks: dict[str, list[str]]


class RoutingFallbacksUpdateRequest(_Request):
    fallbacks: dict[str, list[str]]
    expected_revision: int | None = None


class AdminStatusResponse(_Response):
    status: str
    revision: int
    started_at: str
    uptime_seconds: float
    backend: str
    model_count: int
    provider_count: int
    managed_key_count: int
    routing_enabled: bool
    telemetry_enabled: bool
    key_ring_active_version: str | None
    audit_retention_days: int


class AdminHealthResponse(_Response):
    healthy: bool
    storage: dict[str, Any]
    key_ring: dict[str, Any]
    revision: int


class AdminStatsResponse(_Response):
    summary: dict[str, Any]
    models: list[ModelMetricsAggregate]


class AuditEventResponse(_Response):
    id: int
    occurred_at: datetime
    actor: str
    action: str
    resource_type: str
    resource_id: str
    outcome: AuditOutcome
    correlation_id: str
    revision: int | None = None
    changed_fields: list[str] | None = None
    key_version_id: str | None = None
    reason_code: str | None = None


class AuditListResponse(_Response):
    items: list[AuditEventResponse]
    total: int
    limit: int
    offset: int
    retention_days: int


class AuditPruneRequest(_Request):
    retention_days: int | None = None


class AuditPruneResponse(_Response):
    pruned_count: int
    retention_days: int


class DecisionSummaryResponse(_Response):
    id: int
    request_id: str | None
    created_at: str
    provider: str
    model_id: str
    outcome: str
    http_status: int | None
    latency_ms: float | None
    ttfb_ms: float | None
    reserved_tokens: int | None
    actual_tokens: int | None
    selected: str | None
    score: float | None
    excluded_count: int | None
    legacy: bool


class DecisionListResponse(_Response):
    items: list[DecisionSummaryResponse]
    total: int
    limit: int
    offset: int
    next_offset: int | None


class DecisionDetailResponse(DecisionSummaryResponse):
    tool_requested: bool
    tool_valid: bool | None
    structured_requested: bool
    structured_valid: bool | None
    decision: dict[str, Any] | None


class RoutingPreviewRequirements(_Request):
    input_tokens: int = Field(default=0, ge=0)
    reserved_output: int | None = Field(default=None, ge=0)
    requires_tools: bool = False
    requires_vision: bool = False
    requires_json_schema: bool = False
    requires_streaming: bool = False


class RoutingPreviewRequest(_Request):
    weights: RoutingWeights | None = None
    latency_ceiling_ms: int | None = Field(default=None, gt=0)
    requirements: RoutingPreviewRequirements = Field(default_factory=RoutingPreviewRequirements)

    @model_validator(mode="before")
    @classmethod
    def _require_complete_weights(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("weights") is not None:
            weights = data["weights"]
            if isinstance(weights, dict):
                required = {"quality", "tool_support", "latency"}
                missing = required - set(weights.keys())
                if missing:
                    raise ValueError(
                        "weights must include all dimensions: quality, tool_support, latency."
                    )
        return data


class RoutingPreviewResponse(_Response):
    revision: int
    routing_enabled: bool
    weights: dict[str, float]
    normalized_weights: dict[str, float]
    latency_ceiling_ms: int
    requirements: dict[str, Any]
    selected: str | None
    score: float | None
    contributions: dict[str, float] | None
    estimates: dict[str, Any]
    candidates: list[dict[str, Any]]
    excluded: list[dict[str, Any]]
