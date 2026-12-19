"""Authenticated ``/admin/v1/*`` REST surface (Issue #29, T121–T127)."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from free_router.api.admin_auth import require_admin_auth, resolve_expected_revision
from free_router.api.admin_schemas import (
    AuditPruneRequest,
    CapabilitiesUpdateRequest,
    CooldownPolicyUpdateRequest,
    KeyRingRotateRequest,
    ModelCooldownUpdateRequest,
    ModelQuotaUpdateRequest,
    ModelUpsertRequest,
    ProviderKeyCreateRequest,
    ProviderKeyRotateSecretRequest,
    ProviderKeyStatusRequest,
    ProviderUpdateRequest,
    QuotaPolicyUpdateRequest,
    RoutingFallbacksUpdateRequest,
    RoutingWeightsUpdateRequest,
)
from free_router.core.admin import AdminService, AdminValidationError, _format_pydantic_error
from free_router.core.config import ModelConfig, QuotaConfig
from free_router.storage.models import AuditOutcome, AuditQuery

__all__ = ["admin_router"]

admin_router = APIRouter(
    prefix="/admin/v1",
    tags=["admin"],
    dependencies=[Depends(require_admin_auth)],
)


def _service(request: Request) -> AdminService:
    service: AdminService = request.app.state.admin_service
    return service


def _correlation(request: Request) -> str:
    value = getattr(request.app.state, "request_id", None)
    return value if isinstance(value, str) and value else "unknown"


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------


@admin_router.get("/providers")
async def list_providers(request: Request) -> dict[str, Any]:
    service = _service(request)
    return {
        "providers": await service.list_providers(),
        "revision": await service.current_revision(),
    }


@admin_router.get("/providers/{provider}")
async def get_provider(provider: str, request: Request) -> dict[str, Any]:
    service = _service(request)
    view = await service.get_provider(provider)
    view["revision"] = await service.current_revision()
    return view


@admin_router.put("/providers/{provider}")
async def update_provider(
    provider: str, body: ProviderUpdateRequest, request: Request
) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    return await _service(request).set_provider_enabled(
        provider,
        enabled=body.enabled,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


# ---------------------------------------------------------------------------
# Provider keys
# ---------------------------------------------------------------------------


@admin_router.get("/providers/{provider}/keys")
async def list_provider_keys(provider: str, request: Request) -> dict[str, Any]:
    service = _service(request)
    items = await service.list_provider_keys(provider)
    return {"provider": provider, "keys": items, "revision": await service.current_revision()}


@admin_router.post("/providers/{provider}/keys")
async def create_provider_key(
    provider: str, body: ProviderKeyCreateRequest, request: Request
) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    return await _service(request).create_provider_key(
        provider,
        body.alias,
        body.api_key.get_secret_value(),
        enabled=body.enabled,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


@admin_router.get("/providers/{provider}/keys/{alias}")
async def get_provider_key(provider: str, alias: str, request: Request) -> dict[str, Any]:
    service = _service(request)
    item = await service.get_provider_key(provider, alias)
    item["revision_current"] = await service.current_revision()
    return item


@admin_router.put("/providers/{provider}/keys/{alias}")
async def rotate_provider_key(
    provider: str, alias: str, body: ProviderKeyRotateSecretRequest, request: Request
) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    return await _service(request).rotate_provider_key(
        provider,
        alias,
        plaintext_key=body.api_key.get_secret_value(),
        enabled=body.enabled,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


@admin_router.patch("/providers/{provider}/keys/{alias}")
async def update_provider_key_status(
    provider: str, alias: str, body: ProviderKeyStatusRequest, request: Request
) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    return await _service(request).set_provider_key_enabled(
        provider,
        alias,
        enabled=body.enabled,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


@admin_router.delete("/providers/{provider}/keys/{alias}")
async def delete_provider_key(provider: str, alias: str, request: Request) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), None)
    return await _service(request).delete_provider_key(
        provider,
        alias,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


# ---------------------------------------------------------------------------
# Key ring
# ---------------------------------------------------------------------------


@admin_router.get("/key-ring")
async def get_key_ring(request: Request) -> dict[str, Any]:
    return await _service(request).get_key_ring_status()


@admin_router.post("/key-ring/rotate")
async def rotate_key_ring(body: KeyRingRotateRequest, request: Request) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    result = await _service(request).rotate_key_ring_version(
        source_version_id=body.source_version_id,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )
    return {
        "active_version_id": result.active_version_id,
        "rotated_count": result.rotated_count,
        "new_revision": result.new_revision,
        "rotated_keys": [list(pair) for pair in result.rotated_keys],
    }


# ---------------------------------------------------------------------------
# Models & capabilities
# ---------------------------------------------------------------------------


@admin_router.get("/models")
async def list_models(request: Request) -> dict[str, Any]:
    service = _service(request)
    return {
        "models": await service.list_models(),
        "revision": await service.current_revision(),
    }


# Registered before ``/{model_id:path}`` so the literal suffix is matched.
@admin_router.put("/models/{model_id:path}/capabilities")
async def update_model_capabilities(
    model_id: str, body: CapabilitiesUpdateRequest, request: Request
) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    return await _service(request).update_model_capabilities(
        model_id,
        body.capabilities,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


@admin_router.get("/models/{model_id:path}")
async def get_model(model_id: str, request: Request) -> dict[str, Any]:
    return await _service(request).get_model(model_id)


@admin_router.put("/models/{model_id:path}")
async def upsert_model(model_id: str, body: ModelUpsertRequest, request: Request) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    data = body.model_dump(exclude={"expected_revision"}, mode="python")
    try:
        model = ModelConfig.model_validate(data)
    except ValidationError as exc:
        raise AdminValidationError(_format_pydantic_error(exc)) from exc
    return await _service(request).upsert_model(
        model_id,
        model,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


@admin_router.delete("/models/{model_id:path}")
async def delete_model(model_id: str, request: Request) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), None)
    return await _service(request).delete_model_override(
        model_id,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


# ---------------------------------------------------------------------------
# Quotas & cooldowns
# ---------------------------------------------------------------------------


@admin_router.get("/quotas")
async def get_quotas(request: Request) -> dict[str, Any]:
    return await _service(request).get_quotas()


@admin_router.put("/quotas")
async def update_quota_policy(body: QuotaPolicyUpdateRequest, request: Request) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    try:
        policy = QuotaConfig.model_validate(
            {
                "estimation_safety_margin": body.estimation_safety_margin,
                "output_token_assumption": body.output_token_assumption,
            }
        )
    except ValidationError as exc:
        raise AdminValidationError(_format_pydantic_error(exc)) from exc
    return await _service(request).update_quota_policy(
        policy,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


@admin_router.put("/quotas/models/{model_id:path}")
async def update_model_quota(
    model_id: str, body: ModelQuotaUpdateRequest, request: Request
) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    return await _service(request).update_model_quota(
        model_id,
        body.quota,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


@admin_router.get("/cooldowns")
async def get_cooldowns(request: Request) -> dict[str, Any]:
    return await _service(request).get_cooldowns()


@admin_router.put("/cooldowns")
async def update_cooldown_policy(
    body: CooldownPolicyUpdateRequest, request: Request
) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    return await _service(request).update_cooldown_policy(
        max_cooldown_seconds=body.max_cooldown_seconds,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


@admin_router.put("/cooldowns/models/{model_id:path}")
async def update_model_cooldown(
    model_id: str, body: ModelCooldownUpdateRequest, request: Request
) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    return await _service(request).update_model_cooldown(
        model_id,
        body.cooldown_seconds,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


@admin_router.delete("/cooldowns/active/{provider}/{model_id:path}")
async def clear_active_cooldown(
    provider: str,
    model_id: str,
    request: Request,
    expected_revision: int | None = Query(default=None),
) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), expected_revision)
    return await _service(request).clear_active_cooldown(
        provider,
        model_id,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


@admin_router.get("/routing/weights")
async def get_routing_weights(request: Request) -> dict[str, Any]:
    return await _service(request).get_routing_weights()


@admin_router.put("/routing/weights")
async def update_routing_weights(
    body: RoutingWeightsUpdateRequest, request: Request
) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    return await _service(request).update_routing_weights(
        weights=body.weights,
        latency_ceiling_ms=body.latency_ceiling_ms,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


@admin_router.get("/routing/fallbacks")
async def get_routing_fallbacks(request: Request) -> dict[str, Any]:
    return await _service(request).get_routing_fallbacks()


@admin_router.put("/routing/fallbacks")
async def update_routing_fallbacks(
    body: RoutingFallbacksUpdateRequest, request: Request
) -> dict[str, Any]:
    expected = resolve_expected_revision(request.headers.get("if-match"), body.expected_revision)
    if not body.fallbacks:
        raise AdminValidationError("At least one model fallback mapping is required.")
    return await _service(request).update_routing_fallbacks(
        fallbacks=body.fallbacks,
        expected_revision=expected,
        correlation_id=_correlation(request),
    )


# ---------------------------------------------------------------------------
# Status, health, statistics
# ---------------------------------------------------------------------------


@admin_router.get("/status")
async def get_status(request: Request) -> dict[str, Any]:
    return await _service(request).get_status()


@admin_router.get("/health")
async def get_admin_health(request: Request) -> JSONResponse:
    health, payload = await _service(request).get_health()
    return JSONResponse(
        status_code=200 if health.healthy else 503,
        content=payload,
    )


@admin_router.get("/stats")
async def get_statistics(request: Request) -> dict[str, Any]:
    summary, aggregates = await _service(request).get_statistics()
    return {
        "summary": asdict(summary),
        "models": [asdict(item) for item in aggregates],
    }


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


@admin_router.get("/audit")
async def list_audit(
    request: Request,
    resource_type: str | None = None,
    resource_id: str | None = None,
    actor: str | None = None,
    action: str | None = None,
    outcome: AuditOutcome | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    service = _service(request)
    query = AuditQuery(
        resource_type=resource_type,
        resource_id=resource_id,
        actor=actor,
        action=action,
        outcome=outcome,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
    )
    items, total = await service.list_audit_events(query)
    return {
        "items": [
            {
                "id": item.id,
                "occurred_at": item.occurred_at,
                "actor": item.actor,
                "action": item.action,
                "resource_type": item.resource_type,
                "resource_id": item.resource_id,
                "outcome": item.outcome.value,
                "correlation_id": item.correlation_id,
                "revision": item.revision,
                "changed_fields": (
                    list(item.changed_fields) if item.changed_fields is not None else None
                ),
                "key_version_id": item.key_version_id,
                "reason_code": item.reason_code,
            }
            for item in items
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
        "retention_days": service.audit_retention_days,
    }


@admin_router.post("/audit/prune")
async def prune_audit(request: Request, body: AuditPruneRequest | None = None) -> dict[str, Any]:
    service = _service(request)
    requested = body.retention_days if body is not None else None
    effective_days = requested if requested is not None else service.audit_retention_days
    pruned = await service.prune_audit_events(
        retention_days=requested,
        correlation_id=_correlation(request),
    )
    return {"pruned_count": pruned, "retention_days": effective_days}
