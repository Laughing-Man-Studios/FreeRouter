"""Administrative management service layer and transactional audit logging (Issue #29).

Depends strictly on :class:`free_router.storage.StorageBackend` and domain
services (:class:`SecretStore`, :class:`RuntimeSnapshot`); contains zero direct
SQLite, ``aiosqlite``, or SQLAlchemy imports (ADR-0014).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from pydantic import ValidationError

from free_router.core.capabilities import RequestRequirements
from free_router.core.config import (
    KEY_ALIAS_PATTERN,
    Capabilities,
    Config,
    ConfigError,
    ModelConfig,
    QuotaConfig,
    RoutingConfig,
    RoutingWeights,
    key_cap_for,
    key_env_var,
)
from free_router.core.exceptions import (
    NoAvailableCapacityError,
    RouterBaseError,
)
from free_router.core.routing import RoutingPreview, preview_selection
from free_router.core.snapshot import (
    RuntimeSnapshot,
    build_candidate_snapshot,
    cooldown_durations_from_config,
    dimensions_from_config,
)
from free_router.core.telemetry import TelemetryRecorder
from free_router.keys.errors import (
    KeyRingConfigError,
    KeyRotationError,
    SecretStoreError,
)
from free_router.keys.store import KeyVersionRotationResult, SecretStore
from free_router.providers.base import supported_providers
from free_router.providers.health_check import (
    HealthCheckState,
    key_metadata_fingerprint,
    run_health_check,
)
from free_router.providers.pacing import ProviderPacer
from free_router.providers.templates import (
    BUILTIN_CUSTOM_PROVIDERS,
    TemplateCatalog,
)
from free_router.quota.breaker import ContextBreaker
from free_router.quota.cooldown import CooldownManager
from free_router.quota.dimensions import QuotaDimension
from free_router.quota.tracker import QuotaTracker
from free_router.storage.errors import (
    DuplicateRecordError,
    RecordNotFoundError,
    RevisionConflictError,
    StorageError,
    StorageUnavailableError,
)
from free_router.storage.models import (
    AuditEventInput,
    AuditEventRecord,
    AuditOutcome,
    AuditQuery,
    DecisionDetailRecord,
    DecisionQuery,
    DecisionSummaryRecord,
    ManagedConfigRecord,
    ManagedResourceType,
    ModelMetricsAggregate,
    ObservationSummary,
    ProviderKeyMetadata,
    StorageHealth,
    WindowedStatsSummary,
)
from free_router.storage.protocol import StorageBackend

__all__ = [
    "AdminAuthError",
    "AdminBaseError",
    "AdminConflictError",
    "AdminNotFoundError",
    "AdminService",
    "AdminUnavailableError",
    "AdminValidationError",
]

logger = logging.getLogger(__name__)

# Set when a rejection has already been audited for the current request task.
_rejection_marked: ContextVar[str | None] = ContextVar(
    "free_router_admin_rejection_marked", default=None
)


def reset_rejection_marker() -> None:
    """Clear the per-request rejection marker at request entry."""
    _rejection_marked.set(None)


def rejection_was_recorded(correlation_id: str) -> bool:
    """Return ``True`` when a rejected audit row was already recorded."""
    return _rejection_marked.get() == correlation_id


class AdminBaseError(Exception):
    """Base exception for Admin API failures mapped to safe JSON envelopes."""

    status_code: int = 500
    code: str = "admin_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code


class AdminAuthError(AdminBaseError):
    """Authentication failed (HTTP 401)."""

    status_code = 401
    code = "unauthorized"


class AdminUnavailableError(AdminBaseError):
    """Administrative surface or backend state is unavailable (HTTP 503)."""

    status_code = 503
    code = "admin_unavailable"


class AdminNotFoundError(AdminBaseError):
    """Requested administrative resource does not exist (HTTP 404)."""

    status_code = 404
    code = "not_found"


class AdminConflictError(AdminBaseError):
    """Stale deployment revision or conflicting resource state (HTTP 409)."""

    status_code = 409
    code = "conflict"


class AdminValidationError(AdminBaseError):
    """Administrative request failed validation (HTTP 422)."""

    status_code = 422
    code = "validation_error"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _format_pydantic_error(exc: ValidationError) -> str:
    """Format validation errors without echoing raw input values."""
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ())) or "<root>"
        parts.append(f"{loc}: {err.get('type', 'invalid')}")
    return "; ".join(parts)


class AdminService:
    """Orchestrates validated reads, transactional mutations, snapshots, and audit."""

    def __init__(
        self,
        *,
        storage: StorageBackend,
        secret_store: SecretStore,
        base_config: Config,
        get_snapshot: Callable[[], RuntimeSnapshot],
        publish_snapshot: Callable[[RuntimeSnapshot], None],
        quota: QuotaTracker,
        cooldown: CooldownManager,
        breaker: ContextBreaker,
        http_client: httpx.AsyncClient,
        telemetry: TelemetryRecorder | None = None,
        audit_retention_days: int = 90,
        started_at: datetime | None = None,
        template_catalog: TemplateCatalog | None = None,
        pacer: ProviderPacer | None = None,
        health_state: HealthCheckState | None = None,
    ) -> None:
        self._storage = storage
        self._secret_store = secret_store
        self._base_config = base_config
        self._get_snapshot = get_snapshot
        self._publish_snapshot = publish_snapshot
        self._quota = quota
        self._cooldown = cooldown
        self._breaker = breaker
        self._http_client = http_client
        self._telemetry = telemetry
        self._audit_retention_days = audit_retention_days
        self._started_at = started_at or _utc_now()
        self._started_monotonic = time.monotonic()
        self._template_catalog = template_catalog or TemplateCatalog()
        self._pacer = pacer
        self._health_state = health_state or HealthCheckState()
        self._mutation_lock = asyncio.Lock()

    @property
    def audit_retention_days(self) -> int:
        return self._audit_retention_days

    @property
    def current_snapshot(self) -> RuntimeSnapshot:
        return self._get_snapshot()

    # ------------------------------------------------------------------
    # Best-effort audit helpers (rejected mutations, auth & decrypt)
    # ------------------------------------------------------------------

    async def _append_audit_safe(self, event: AuditEventInput) -> None:
        try:
            await self._storage.audit.append(event)
        except Exception:
            logger.warning(
                "audit_append_failed",
                extra={"event": "audit_append_failed", "error_category": event.action},
            )

    async def record_auth_failure(
        self,
        *,
        resource_id: str,
        correlation_id: str,
        reason_code: str,
    ) -> None:
        """Record a failed Admin authentication attempt without credential material."""
        await self._append_audit_safe(
            AuditEventInput(
                occurred_at=_utc_now(),
                actor="anonymous",
                action="auth.failed",
                resource_type="admin_auth",
                resource_id=resource_id,
                outcome=AuditOutcome.FAILED,
                correlation_id=correlation_id,
                reason_code=reason_code,
            )
        )
        _rejection_marked.set(correlation_id)

    async def record_decrypt_failure(
        self,
        provider: str,
        alias: str,
        key_version_id: str,
        reason_code: str,
    ) -> None:
        """Record a managed-key decryption failure by provider, alias, and key version."""
        await self._append_audit_safe(
            AuditEventInput(
                occurred_at=_utc_now(),
                actor="system",
                action="key.decrypt_failed",
                resource_type="provider_key",
                resource_id=f"{provider}/{alias}",
                outcome=AuditOutcome.ERROR,
                correlation_id=uuid.uuid4().hex,
                key_version_id=key_version_id,
                reason_code=reason_code,
            )
        )

    async def _record_rejected(
        self,
        *,
        action: str,
        resource_type: str,
        resource_id: str,
        correlation_id: str,
        reason_code: str,
        revision: int | None = None,
        changed_fields: tuple[str, ...] | None = None,
        key_version_id: str | None = None,
    ) -> None:
        await self._append_audit_safe(
            AuditEventInput(
                occurred_at=_utc_now(),
                actor="operator",
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                outcome=AuditOutcome.REJECTED,
                correlation_id=correlation_id,
                revision=revision,
                changed_fields=changed_fields,
                key_version_id=key_version_id,
                reason_code=reason_code,
            )
        )
        _rejection_marked.set(correlation_id)

    async def record_rejected_request(
        self,
        *,
        action: str,
        resource_type: str,
        resource_id: str,
        correlation_id: str,
        reason_code: str,
        changed_fields: tuple[str, ...] | None = None,
    ) -> None:
        """Record one rejected administrative mutation (public entry point)."""
        await self._record_rejected(
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            correlation_id=correlation_id,
            reason_code=reason_code,
            changed_fields=changed_fields,
        )

    async def prune_audit_events(
        self,
        *,
        retention_days: int | None = None,
        actor: str = "system",
        correlation_id: str | None = None,
    ) -> int:
        """Prune audit events older than ``retention_days`` and record the maintenance event."""
        days = self._audit_retention_days if retention_days is None else retention_days
        if days < 1:
            raise AdminValidationError("retention_days must be at least 1.")
        cutoff = _utc_now() - timedelta(days=days)
        try:
            pruned = await self._storage.audit.prune_older_than(cutoff)
            await self._storage.audit.append(
                AuditEventInput(
                    occurred_at=_utc_now(),
                    actor=actor,
                    action="audit.prune",
                    resource_type="audit_events",
                    resource_id="retention",
                    outcome=AuditOutcome.SUCCESS,
                    correlation_id=correlation_id or uuid.uuid4().hex,
                    changed_fields=(f"pruned_{pruned}",),
                    reason_code="retention_pruned",
                )
            )
        except StorageError as exc:
            raise AdminUnavailableError(str(exc), code=exc.code) from exc
        return pruned

    # ------------------------------------------------------------------
    # Internal candidate-snapshot construction & publication
    # ------------------------------------------------------------------

    def _build_candidate(
        self,
        *,
        revision: int,
        managed_records: Sequence[ManagedConfigRecord],
        managed_keys: Sequence[ProviderKeyMetadata],
    ) -> RuntimeSnapshot:
        snap = self._get_snapshot()
        return build_candidate_snapshot(
            revision=revision,
            base_config=self._base_config,
            managed_records=managed_records,
            managed_keys=managed_keys,
            secret_store=self._secret_store,
            quota=self._quota,
            cooldown=self._cooldown,
            breaker=self._breaker,
            http_client=self._http_client,
            telemetry=self._telemetry,
            previous_key_manager=snap.dispatcher.key_manager,
            pacer=self._pacer,
        )

    async def _apply_snapshot_and_trackers(self, candidate: RuntimeSnapshot) -> None:
        cfg = candidate.config
        await self._quota.reconfigure(
            dimensions_from_config(cfg),
            safety_margin=cfg.quota.estimation_safety_margin,
            output_token_assumption=cfg.quota.output_token_assumption,
        )
        durations = cooldown_durations_from_config(cfg)
        self._cooldown.update_policy(durations, max_cooldown_seconds=cfg.max_cooldown_seconds)
        self._breaker.update_durations(durations)
        self._publish_snapshot(candidate)

    @staticmethod
    def _env_key_exists(provider: str, alias: str) -> bool:
        return bool(os.environ.get(key_env_var(provider, alias)))

    def _key_source(
        self, provider: str, alias: str, managed_map: Mapping[tuple[str, str], ProviderKeyMetadata]
    ) -> str:
        has_managed = (provider, alias) in managed_map
        has_env = self._env_key_exists(provider, alias)
        if has_managed and has_env:
            return "managed_overriding_env"
        if has_managed:
            return "managed"
        return "environment"

    def _validate_provider(self, provider: str) -> str:
        cleaned = provider.strip()
        registry = self._get_snapshot().provider_registry
        if cleaned not in supported_providers(registry):
            raise AdminNotFoundError(
                "Requested provider is not supported.", code="provider_not_found"
            )
        return cleaned

    @staticmethod
    def _validate_alias(alias: str) -> str:
        if not KEY_ALIAS_PATTERN.match(alias):
            raise AdminValidationError(f"Key alias must match {KEY_ALIAS_PATTERN.pattern}.")
        return alias

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    async def current_revision(self) -> int:
        return await self._storage.configs.current_revision()

    async def list_providers(self) -> list[dict[str, Any]]:
        snap = self._get_snapshot()
        result: list[dict[str, Any]] = []
        for provider in sorted(supported_providers(snap.provider_registry)):
            result.append(await self._build_provider_view(provider, snap))
        return result

    async def get_provider(self, provider: str) -> dict[str, Any]:
        prov = self._validate_provider(provider)
        return await self._build_provider_view(prov, self._get_snapshot())

    async def _build_provider_view(self, provider: str, snap: RuntimeSnapshot) -> dict[str, Any]:
        models = [m.id for m in snap.config.models if m.provider == provider]
        aliases: set[str] = set()
        for m in snap.config.models:
            if m.provider == provider:
                aliases.update(m.key_aliases)
        for p, alias in snap.managed_keys:
            if p == provider:
                aliases.add(alias)
        tpl = snap.provider_registry.templates.get(provider)
        origin = "template" if tpl is not None else "builtin"
        return {
            "provider": provider,
            "enabled": snap.is_provider_enabled(provider),
            "key_cap": key_cap_for(provider),
            "models": models,
            "key_aliases": sorted(aliases),
            "managed_key_count": sum(1 for p, _ in snap.managed_keys if p == provider),
            "origin": origin,
            "template_status": tpl.status if tpl is not None else None,
            "pooling_policy": tpl.compliance.pooling_policy if tpl is not None else None,
            "health_check": self._health_state.summary_for(provider),
        }

    async def list_provider_templates(self) -> dict[str, Any]:
        snap = self._get_snapshot()
        rev = await self._storage.configs.current_revision()
        items: list[dict[str, Any]] = []
        for tpl in self._template_catalog.list_sorted():
            registered = tpl.name in snap.provider_registry.templates
            enabled: bool | None = None
            if registered or tpl.name in BUILTIN_CUSTOM_PROVIDERS:
                enabled = snap.is_provider_enabled(tpl.name)
            items.append(
                {
                    "name": tpl.name,
                    "display_name": tpl.display_name,
                    "protocol": tpl.protocol,
                    "status": tpl.status,
                    "base_url": tpl.base_url,
                    "pooling_policy": tpl.compliance.pooling_policy,
                    "registrable": tpl.protocol == "openai_compatible",
                    "registered": registered,
                    "enabled": enabled,
                }
            )
        return {"templates": items, "revision": rev}

    async def get_provider_template(self, name: str) -> dict[str, Any]:
        tpl = self._template_catalog.get(name.strip())
        if tpl is None:
            raise AdminNotFoundError(
                f"Provider template '{name}' was not found.", code="template_not_found"
            )
        snap = self._get_snapshot()
        rev = await self._storage.configs.current_revision()
        registered = tpl.name in snap.provider_registry.templates
        enabled: bool | None = None
        if registered or tpl.name in BUILTIN_CUSTOM_PROVIDERS:
            enabled = snap.is_provider_enabled(tpl.name)
        payload = tpl.model_dump(mode="json")
        payload["registrable"] = tpl.protocol == "openai_compatible"
        payload["registered"] = registered
        payload["enabled"] = enabled
        payload["revision"] = rev
        return payload

    async def list_provider_keys(self, provider: str) -> list[dict[str, Any]]:
        prov = self._validate_provider(provider)
        snap = self._get_snapshot()
        managed_map = snap.managed_keys
        aliases: set[str] = {alias for p, alias in managed_map if p == prov}
        for model in snap.config.models:
            if model.provider == prov:
                for alias in model.key_aliases:
                    if (prov, alias) in managed_map or self._env_key_exists(prov, alias):
                        aliases.add(alias)
        items: list[dict[str, Any]] = []
        for alias in sorted(aliases):
            meta = managed_map.get((prov, alias))
            source = self._key_source(prov, alias, managed_map)
            items.append(
                {
                    "provider": prov,
                    "alias": alias,
                    "source": source,
                    "enabled": meta.enabled if meta is not None else True,
                    "schema_version": meta.schema_version if meta is not None else None,
                    "key_version_id": meta.key_version_id if meta is not None else None,
                    "revision": meta.revision if meta is not None else None,
                    "created_at": meta.created_at if meta is not None else None,
                    "updated_at": meta.updated_at if meta is not None else None,
                }
            )
        return items

    async def get_provider_key(self, provider: str, alias: str) -> dict[str, Any]:
        prov = self._validate_provider(provider)
        for item in await self.list_provider_keys(prov):
            if item["alias"] == alias:
                return item
        raise AdminNotFoundError("Provider key was not found.", code="key_not_found")

    async def get_key_ring_status(self) -> dict[str, Any]:
        ring = self._secret_store.key_ring
        counts: dict[str, int] = {}
        for ver in ring.versions:
            counts[ver] = await self._storage.keys.count_by_key_version(ver)
        retirable = [
            ver for ver in ring.versions if ver != ring.active_version and counts[ver] == 0
        ]
        return {
            "active_version": ring.active_version,
            "configured_versions": list(ring.versions),
            "version_counts": counts,
            "retirable_versions": retirable,
        }

    async def list_models(self) -> list[dict[str, Any]]:
        snap = self._get_snapshot()
        records = {
            rec.resource_key: rec
            for rec in await self._storage.configs.list_all(
                resource_type=ManagedResourceType.MODEL.value
            )
        }
        return [self._model_view(model, records.get(model.id)) for model in snap.config.models]

    async def get_model(self, model_id: str) -> dict[str, Any]:
        snap = self._get_snapshot()
        model = snap.config.model_by_id(model_id)
        if model is None:
            raise AdminNotFoundError("Model was not found.", code="model_not_found")
        rec = await self._storage.configs.get(ManagedResourceType.MODEL.value, model_id)
        return self._model_view(model, rec)

    @staticmethod
    def _model_view(model: ModelConfig, rec: ManagedConfigRecord | None) -> dict[str, Any]:
        data = model.model_dump(mode="json")
        data["managed"] = rec is not None
        data["revision"] = rec.revision if rec is not None else None
        return data

    async def get_quotas(self) -> dict[str, Any]:
        snap = self._get_snapshot()
        usage = self._quota.snapshot_usage()
        models: list[dict[str, Any]] = []
        for model in snap.config.models:
            key = (model.provider, model.provider_id)
            models.append(
                {
                    "id": model.id,
                    "provider": model.provider,
                    "provider_id": model.provider_id,
                    "dimensions": [d.model_dump(mode="json") for d in model.quota],
                    "usage": usage.get(key, []),
                }
            )
        return {
            "revision": snap.revision,
            "policy": snap.config.quota.model_dump(mode="json"),
            "models": models,
        }

    async def get_cooldowns(self) -> dict[str, Any]:
        snap = self._get_snapshot()
        active_cd = [
            {
                "provider": r.provider,
                "model_id": r.model_id,
                "remaining_seconds": round(self._cooldown.remaining(r.provider, r.model_id), 3),
                "reason": r.reason,
                "source": r.source,
                "provider_hint": r.provider_hint,
            }
            for r in self._cooldown.active_records()
        ]
        active_br = [
            {
                "provider": r.provider,
                "model_id": r.model_id,
                "threshold_tokens": r.threshold_tokens,
                "remaining_seconds": round(self._breaker.remaining(r.provider, r.model_id), 3),
                "provider_reported_max": r.provider_reported_max,
            }
            for r in self._breaker.active_records()
        ]
        return {
            "revision": snap.revision,
            "max_cooldown_seconds": snap.config.max_cooldown_seconds,
            "models": [
                {
                    "id": m.id,
                    "provider": m.provider,
                    "provider_id": m.provider_id,
                    "cooldown_seconds": m.cooldown_seconds,
                }
                for m in snap.config.models
            ],
            "active_cooldowns": active_cd,
            "active_breakers": active_br,
        }

    async def get_routing_weights(self) -> dict[str, Any]:
        snap = self._get_snapshot()
        if snap.config.routing is None:
            return {
                "revision": snap.revision,
                "enabled": False,
                "weights": None,
                "latency_ceiling_ms": None,
            }
        return {
            "revision": snap.revision,
            "enabled": True,
            "weights": snap.config.routing.weights.model_dump(mode="json"),
            "latency_ceiling_ms": snap.config.routing.latency_ceiling_ms,
        }

    async def get_routing_fallbacks(self) -> dict[str, Any]:
        snap = self._get_snapshot()
        return {
            "revision": snap.revision,
            "fallbacks": {m.id: list(m.fallback_models) for m in snap.config.models},
        }

    async def get_status(self) -> dict[str, Any]:
        snap = self._get_snapshot()
        rev = await self._storage.configs.current_revision()
        ring = self._secret_store.key_ring
        return {
            "status": "ok",
            "revision": rev,
            "started_at": self._started_at.isoformat(),
            "uptime_seconds": round(time.monotonic() - self._started_monotonic, 3),
            "backend": self._storage.backend_name,
            "model_count": len(snap.config.models),
            "provider_count": len(supported_providers(snap.provider_registry)),
            "managed_key_count": len(snap.managed_keys),
            "routing_enabled": snap.config.routing is not None,
            "telemetry_enabled": self._telemetry is not None,
            "key_ring_active_version": ring.active_version,
            "audit_retention_days": self._audit_retention_days,
        }

    async def get_health(self) -> tuple[StorageHealth, dict[str, Any]]:
        storage_health = await self._storage.health_check()
        ring = self._secret_store.key_ring
        payload = {
            "healthy": storage_health.healthy,
            "storage": {
                "backend": storage_health.backend,
                "healthy": storage_health.healthy,
                "schema_revision": storage_health.schema_revision,
                "latency_ms": storage_health.latency_ms,
                "diagnostics": storage_health.diagnostics,
                "error_code": storage_health.error_code,
                "detail": storage_health.detail,
            },
            "key_ring": {
                "configured": not ring.is_empty,
                "active_version": ring.active_version,
                "versions": list(ring.versions),
            },
            "revision": self._get_snapshot().revision,
        }
        return storage_health, payload

    async def get_statistics(
        self, *, since: datetime | None = None
    ) -> tuple[ObservationSummary, list[ModelMetricsAggregate]]:
        summary = await self._storage.metrics.summarize_observations(since=since)
        aggregates = await self._storage.metrics.list_model_aggregates()
        return summary, aggregates

    async def get_windowed_statistics(
        self, window: str
    ) -> tuple[WindowedStatsSummary, list[ModelMetricsAggregate]]:
        summary = await self._storage.metrics.summarize_window(window)
        aggregates = await self._storage.metrics.list_model_aggregates()
        return summary, aggregates

    async def list_decisions(self, query: DecisionQuery) -> tuple[list[DecisionSummaryRecord], int]:
        return await self._storage.metrics.list_decisions(query)

    async def get_decision(self, decision_id: int) -> DecisionDetailRecord:
        record = await self._storage.metrics.get_decision(decision_id)
        if record is None:
            raise AdminNotFoundError("Decision not found.", code="decision_not_found")
        return record

    async def preview_routing(
        self,
        *,
        weights: RoutingWeights | None,
        latency_ceiling_ms: int | None,
        input_tokens: int,
        reserved_output: int | None,
        requires_tools: bool,
        requires_vision: bool,
        requires_json_schema: bool,
        requires_streaming: bool,
    ) -> tuple[int, RoutingPreview]:
        """Run a read-only routing preview against the active snapshot."""
        snap = self._get_snapshot()
        if snap.config.routing is None:
            raise AdminValidationError(
                "Routing policy is not configured.", code="routing_not_configured"
            )
        resolved_output = (
            reserved_output
            if reserved_output is not None
            else snap.config.quota.output_token_assumption
        )
        requirements = RequestRequirements(
            requires_tools=requires_tools,
            requires_vision=requires_vision,
            requires_json_schema=requires_json_schema,
            requires_streaming=requires_streaming,
            input_tokens=input_tokens,
            reserved_output=resolved_output,
        )

        def _readonly_probe(model: ModelConfig, estimated_tokens: int) -> RouterBaseError | None:
            if not snap.is_provider_enabled(model.provider):
                return NoAvailableCapacityError(
                    f"Provider '{model.provider}' is disabled by administrative policy."
                )
            try:
                # Reuse the dispatcher's capacity gate so preview cannot drift
                # from dispatch's quota/cooldown/breaker rules (spec §3 step 2).
                snap.dispatcher._check_capacity(model.provider, model.provider_id, estimated_tokens)
            except RouterBaseError as exc:
                return exc
            return None

        estimate_lookup = self._telemetry.estimates_for if self._telemetry is not None else None
        preview = preview_selection(
            snap.config,
            requirements,
            weights=weights,
            latency_ceiling_ms=latency_ceiling_ms,
            capacity_probe=_readonly_probe,
            estimate_lookup=estimate_lookup,
        )
        return snap.revision, preview

    async def list_audit_events(self, query: AuditQuery) -> tuple[list[AuditEventRecord], int]:
        items = await self._storage.audit.list_events(query)
        total = await self._storage.audit.count_events(query)
        return items, total

    # ------------------------------------------------------------------
    # Mutations (4-step pipeline: validate -> candidate -> tx+audit -> swap)
    # ------------------------------------------------------------------

    async def register_provider_from_template(
        self,
        template_name: str,
        *,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        cleaned = template_name.strip()
        async with self._mutation_lock:
            tpl = self._template_catalog.get(cleaned)
            if tpl is None:
                await self._record_rejected(
                    action="provider.register",
                    resource_type=ManagedResourceType.PROVIDER_TEMPLATE.value,
                    resource_id=cleaned,
                    correlation_id=correlation_id,
                    reason_code="template_not_found",
                )
                raise AdminNotFoundError(
                    f"Provider template '{cleaned}' was not found.",
                    code="template_not_found",
                )
            if tpl.protocol != "openai_compatible":
                await self._record_rejected(
                    action="provider.register",
                    resource_type=ManagedResourceType.PROVIDER_TEMPLATE.value,
                    resource_id=tpl.name,
                    correlation_id=correlation_id,
                    reason_code="template_not_registrable",
                )
                raise AdminValidationError(
                    f"Template '{tpl.name}' uses protocol '{tpl.protocol}' and cannot be "
                    "registered via template snapshot.",
                    code="template_not_registrable",
                )
            if tpl.name in BUILTIN_CUSTOM_PROVIDERS:
                await self._record_rejected(
                    action="provider.register",
                    resource_type=ManagedResourceType.PROVIDER_TEMPLATE.value,
                    resource_id=tpl.name,
                    correlation_id=correlation_id,
                    reason_code="provider_exists",
                )
                raise AdminConflictError(
                    f"Provider '{tpl.name}' collides with a built-in custom provider.",
                    code="provider_exists",
                )

            snap = self._get_snapshot()
            is_reregister = tpl.name in snap.provider_registry.templates
            action = "provider.reregister" if is_reregister else "provider.register"
            if is_reregister and snap.is_provider_enabled(tpl.name):
                await self._record_rejected(
                    action=action,
                    resource_type=ManagedResourceType.PROVIDER_TEMPLATE.value,
                    resource_id=tpl.name,
                    correlation_id=correlation_id,
                    reason_code="provider_enabled",
                )
                raise AdminConflictError(
                    f"Provider '{tpl.name}' is enabled; disable it before re-registering.",
                    code="provider_enabled",
                )

            existing_records = await self._storage.configs.list_all()
            existing_keys = await self._storage.keys.list_metadata()
            now = _utc_now()
            snapshot_value = tpl.model_dump(mode="json")
            simulated = [
                r
                for r in existing_records
                if not (
                    r.resource_key == tpl.name
                    and r.resource_type
                    in (
                        ManagedResourceType.PROVIDER_TEMPLATE.value,
                        ManagedResourceType.PROVIDER.value,
                    )
                )
            ]
            simulated.append(
                ManagedConfigRecord(
                    resource_type=ManagedResourceType.PROVIDER_TEMPLATE.value,
                    resource_key=tpl.name,
                    value=snapshot_value,
                    revision=expected_revision + 1,
                    created_at=now,
                    updated_at=now,
                )
            )
            simulated.append(
                ManagedConfigRecord(
                    resource_type=ManagedResourceType.PROVIDER.value,
                    resource_key=tpl.name,
                    value={"enabled": False},
                    revision=expected_revision + 1,
                    created_at=now,
                    updated_at=now,
                )
            )
            try:
                candidate = self._build_candidate(
                    revision=expected_revision + 1,
                    managed_records=simulated,
                    managed_keys=existing_keys,
                )
            except ConfigError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=ManagedResourceType.PROVIDER_TEMPLATE.value,
                    resource_id=tpl.name,
                    correlation_id=correlation_id,
                    reason_code="validation_error",
                )
                raise AdminValidationError(str(exc)) from exc

            try:
                async with self._storage.transaction() as uow:
                    recs = await uow.configs.upsert_many(
                        records=[
                            (
                                ManagedResourceType.PROVIDER_TEMPLATE.value,
                                tpl.name,
                                snapshot_value,
                            ),
                            (
                                ManagedResourceType.PROVIDER.value,
                                tpl.name,
                                {"enabled": False},
                            ),
                        ],
                        expected_revision=expected_revision,
                        now=now,
                    )
                    new_rev = recs[0].revision
                    await uow.audit.append(
                        AuditEventInput(
                            occurred_at=now,
                            actor="operator",
                            action=action,
                            resource_type=ManagedResourceType.PROVIDER_TEMPLATE.value,
                            resource_id=tpl.name,
                            outcome=AuditOutcome.SUCCESS,
                            correlation_id=correlation_id,
                            revision=new_rev,
                            changed_fields=("template_snapshot", "enabled"),
                        )
                    )
            except RevisionConflictError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=ManagedResourceType.PROVIDER_TEMPLATE.value,
                    resource_id=tpl.name,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                    revision=exc.actual_revision,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except StorageError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc

            self._health_state.invalidate(tpl.name)
            await self._apply_snapshot_and_trackers(candidate)
            view = await self._build_provider_view(tpl.name, candidate)
            view["revision"] = new_rev
            return view

    async def run_provider_health_check(
        self,
        provider: str,
        *,
        model_id: str | None,
        key_alias: str | None,
        check_models_list: bool,
        check_completion: bool,
        check_streaming: bool,
        check_tools: bool,
        bypass_cooldown: bool,
        correlation_id: str,
    ) -> dict[str, Any]:
        prov = self._validate_provider(provider)
        snap = self._get_snapshot()
        any_model_probe = check_completion or check_streaming or check_tools
        if any_model_probe and not model_id:
            raise AdminValidationError(
                "model_id is required when completion, streaming, or tool probes are enabled.",
                code="model_id_required",
            )
        model_cfg = None
        if model_id is not None:
            model_cfg = snap.config.model_by_id(model_id)
            if model_cfg is None:
                raise AdminNotFoundError(
                    f"Model '{model_id}' was not found.", code="model_not_found"
                )
            if model_cfg.provider != prov:
                raise AdminValidationError(
                    f"Model '{model_id}' belongs to provider '{model_cfg.provider}', not '{prov}'.",
                    code="provider_mismatch",
                )
        if key_alias is not None:
            known_aliases = {alias for p, alias in snap.managed_keys if p == prov}
            for model in snap.config.models:
                if model.provider == prov:
                    known_aliases.update(model.key_aliases)
            if model_cfg is not None:
                known_aliases.update(model_cfg.key_aliases)
            if key_alias not in known_aliases and not self._env_key_exists(prov, key_alias):
                raise AdminNotFoundError(
                    f"Key alias '{key_alias}' was not found for provider '{prov}'.",
                    code="key_not_found",
                )

        report = await run_health_check(
            provider=prov,
            snapshot=snap,
            http_client=self._http_client,
            pacer=self._pacer,
            model_id=model_id,
            key_alias=key_alias,
            check_models_list=check_models_list,
            check_completion=check_completion,
            check_streaming=check_streaming,
            check_tools=check_tools,
            bypass_cooldown=bypass_cooldown,
        )
        definition_identity = snap.provider_registry.definition_identity(prov)
        key_fp = key_metadata_fingerprint(prov, snap)
        self._health_state.record(
            report,
            definition_identity=definition_identity,
            key_fingerprint=key_fp,
        )
        await self._append_audit_safe(
            AuditEventInput(
                occurred_at=_utc_now(),
                actor="operator",
                action="provider.health_check",
                resource_type=ManagedResourceType.PROVIDER.value,
                resource_id=prov,
                outcome=(
                    AuditOutcome.SUCCESS if report.overall_status == "pass" else AuditOutcome.FAILED
                ),
                correlation_id=correlation_id,
                reason_code=report.overall_status,
            )
        )
        return report.to_dict()

    async def set_provider_enabled(
        self,
        provider: str,
        *,
        enabled: bool,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        action = "provider.update"
        resource_type = ManagedResourceType.PROVIDER.value
        async with self._mutation_lock:
            try:
                prov = self._validate_provider(provider)
            except AdminBaseError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=provider,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                )
                raise

            snap = self._get_snapshot()
            if enabled and not snap.is_provider_enabled(prov):
                definition_identity = snap.provider_registry.definition_identity(prov)
                key_fp = key_metadata_fingerprint(prov, snap)
                if not self._health_state.has_valid_pass(
                    prov,
                    definition_identity=definition_identity,
                    key_fingerprint=key_fp,
                ):
                    await self._record_rejected(
                        action=action,
                        resource_type=resource_type,
                        resource_id=prov,
                        correlation_id=correlation_id,
                        reason_code="health_check_required",
                    )
                    raise AdminConflictError(
                        f"Provider '{prov}' requires a passing health check in this process "
                        "before enabling.",
                        code="health_check_required",
                    )

            existing_records = await self._storage.configs.list_all()
            existing_keys = await self._storage.keys.list_metadata()
            now = _utc_now()
            simulated = [
                r
                for r in existing_records
                if not (r.resource_type == resource_type and r.resource_key == prov)
            ]
            simulated.append(
                ManagedConfigRecord(
                    resource_type=resource_type,
                    resource_key=prov,
                    value={"enabled": enabled},
                    revision=expected_revision + 1,
                    created_at=now,
                    updated_at=now,
                )
            )
            try:
                candidate = self._build_candidate(
                    revision=expected_revision + 1,
                    managed_records=simulated,
                    managed_keys=existing_keys,
                )
            except ConfigError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=prov,
                    correlation_id=correlation_id,
                    reason_code="validation_error",
                )
                raise AdminValidationError(str(exc)) from exc

            try:
                async with self._storage.transaction() as uow:
                    rec = await uow.configs.upsert(
                        resource_type=resource_type,
                        resource_key=prov,
                        value={"enabled": enabled},
                        expected_revision=expected_revision,
                        now=now,
                    )
                    await uow.audit.append(
                        AuditEventInput(
                            occurred_at=now,
                            actor="operator",
                            action=action,
                            resource_type=resource_type,
                            resource_id=prov,
                            outcome=AuditOutcome.SUCCESS,
                            correlation_id=correlation_id,
                            revision=rec.revision,
                            changed_fields=("enabled",),
                        )
                    )
            except RevisionConflictError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=prov,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                    revision=exc.actual_revision,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except StorageUnavailableError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc
            except StorageError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc

            await self._apply_snapshot_and_trackers(candidate)
            view = await self._build_provider_view(prov, candidate)
            view["revision"] = rec.revision
            return view

    async def create_provider_key(
        self,
        provider: str,
        alias: str,
        plaintext_key: str,
        *,
        enabled: bool,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        action = "key.create"
        resource_type = "provider_key"
        resource_id = f"{provider}/{alias}"
        async with self._mutation_lock:
            try:
                prov = self._validate_provider(provider)
                key_alias = self._validate_alias(alias)
                if not plaintext_key or not plaintext_key.strip():
                    raise AdminValidationError("api_key must not be empty.")
                active_version, _ = self._secret_store.key_ring.active_key()
            except (AdminBaseError, KeyRingConfigError) as exc:
                reason = exc.code if isinstance(exc, (AdminBaseError, SecretStoreError)) else "err"
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=reason,
                )
                if isinstance(exc, KeyRingConfigError):
                    raise AdminUnavailableError(str(exc), code=exc.code) from exc
                raise

            existing_records = await self._storage.configs.list_all()
            existing_keys = await self._storage.keys.list_metadata()
            cap = key_cap_for(prov)
            if cap is not None and not any(
                k.provider == prov and k.alias == key_alias for k in existing_keys
            ):
                snap = self._get_snapshot()
                aliases = {k.alias for k in existing_keys if k.provider == prov}
                for model in snap.config.models:
                    if model.provider == prov:
                        aliases.update(model.key_aliases)
                aliases.discard(key_alias)
                if len(aliases) >= cap:
                    await self._record_rejected(
                        action=action,
                        resource_type=resource_type,
                        resource_id=resource_id,
                        correlation_id=correlation_id,
                        reason_code="key_cap_exceeded",
                    )
                    raise AdminValidationError(
                        f"Provider '{prov}' permits at most {cap} key aliases."
                    )
            now = _utc_now()
            simulated_meta = ProviderKeyMetadata(
                provider=prov,
                alias=key_alias,
                schema_version=1,
                key_version_id=active_version,
                enabled=enabled,
                revision=expected_revision + 1,
                created_at=now,
                updated_at=now,
            )
            try:
                candidate = self._build_candidate(
                    revision=expected_revision + 1,
                    managed_records=existing_records,
                    managed_keys=[*existing_keys, simulated_meta],
                )
            except ConfigError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code="validation_error",
                )
                raise AdminValidationError(str(exc)) from exc

            try:
                async with self._storage.transaction() as uow:
                    meta = await self._secret_store.create_key(
                        prov,
                        key_alias,
                        plaintext_key,
                        enabled=enabled,
                        expected_revision=expected_revision,
                        now=now,
                        uow=uow,
                    )
                    await uow.audit.append(
                        AuditEventInput(
                            occurred_at=now,
                            actor="operator",
                            action=action,
                            resource_type=resource_type,
                            resource_id=resource_id,
                            outcome=AuditOutcome.SUCCESS,
                            correlation_id=correlation_id,
                            revision=meta.revision,
                            changed_fields=("api_key", "enabled"),
                            key_version_id=meta.key_version_id,
                        )
                    )
            except RevisionConflictError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                    revision=exc.actual_revision,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except DuplicateRecordError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except StorageError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc

            self._health_state.invalidate(prov)
            await self._apply_snapshot_and_trackers(candidate)
            return self._key_meta_view(meta, candidate.managed_keys)

    async def rotate_provider_key(
        self,
        provider: str,
        alias: str,
        *,
        plaintext_key: str,
        enabled: bool | None,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        action = "key.rotate_secret"
        resource_type = "provider_key"
        resource_id = f"{provider}/{alias}"
        async with self._mutation_lock:
            try:
                prov = self._validate_provider(provider)
                key_alias = self._validate_alias(alias)
                if not plaintext_key or not plaintext_key.strip():
                    raise AdminValidationError("api_key must not be empty.")
                active_version, _ = self._secret_store.key_ring.active_key()
            except (AdminBaseError, KeyRingConfigError) as exc:
                reason = exc.code if isinstance(exc, (AdminBaseError, SecretStoreError)) else "err"
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=reason,
                )
                if isinstance(exc, KeyRingConfigError):
                    raise AdminUnavailableError(str(exc), code=exc.code) from exc
                raise

            existing_records = await self._storage.configs.list_all()
            existing_keys = await self._storage.keys.list_metadata()
            now = _utc_now()
            changed = ("api_key",) if enabled is None else ("api_key", "enabled")
            simulated_keys = [
                ProviderKeyMetadata(
                    provider=k.provider,
                    alias=k.alias,
                    schema_version=k.schema_version,
                    key_version_id=active_version,
                    enabled=k.enabled if enabled is None else enabled,
                    revision=expected_revision + 1,
                    created_at=k.created_at,
                    updated_at=now,
                )
                if (k.provider == prov and k.alias == key_alias)
                else k
                for k in existing_keys
            ]
            try:
                candidate = self._build_candidate(
                    revision=expected_revision + 1,
                    managed_records=existing_records,
                    managed_keys=simulated_keys,
                )
            except ConfigError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code="validation_error",
                )
                raise AdminValidationError(str(exc)) from exc

            try:
                async with self._storage.transaction() as uow:
                    meta = await self._secret_store.rotate_key_secret(
                        prov,
                        key_alias,
                        plaintext_key,
                        enabled=enabled,
                        expected_revision=expected_revision,
                        now=now,
                        uow=uow,
                    )
                    await uow.audit.append(
                        AuditEventInput(
                            occurred_at=now,
                            actor="operator",
                            action=action,
                            resource_type=resource_type,
                            resource_id=resource_id,
                            outcome=AuditOutcome.SUCCESS,
                            correlation_id=correlation_id,
                            revision=meta.revision,
                            changed_fields=changed,
                            key_version_id=meta.key_version_id,
                        )
                    )
            except RevisionConflictError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                    revision=exc.actual_revision,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except RecordNotFoundError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                )
                raise AdminNotFoundError(str(exc), code="key_not_found") from exc
            except StorageError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc

            self._health_state.invalidate(prov)
            await self._apply_snapshot_and_trackers(candidate)
            return self._key_meta_view(meta, candidate.managed_keys)

    async def set_provider_key_enabled(
        self,
        provider: str,
        alias: str,
        *,
        enabled: bool,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        action = "key.enable" if enabled else "key.disable"
        resource_type = "provider_key"
        resource_id = f"{provider}/{alias}"
        async with self._mutation_lock:
            try:
                prov = self._validate_provider(provider)
                key_alias = self._validate_alias(alias)
            except AdminBaseError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                )
                raise

            existing_records = await self._storage.configs.list_all()
            existing_keys = await self._storage.keys.list_metadata()
            now = _utc_now()
            simulated_keys = [
                ProviderKeyMetadata(
                    provider=k.provider,
                    alias=k.alias,
                    schema_version=k.schema_version,
                    key_version_id=k.key_version_id,
                    enabled=enabled,
                    revision=expected_revision + 1,
                    created_at=k.created_at,
                    updated_at=now,
                )
                if (k.provider == prov and k.alias == key_alias)
                else k
                for k in existing_keys
            ]
            candidate = self._build_candidate(
                revision=expected_revision + 1,
                managed_records=existing_records,
                managed_keys=simulated_keys,
            )

            try:
                async with self._storage.transaction() as uow:
                    meta = await self._secret_store.set_key_enabled(
                        prov,
                        key_alias,
                        enabled=enabled,
                        expected_revision=expected_revision,
                        now=now,
                        uow=uow,
                    )
                    await uow.audit.append(
                        AuditEventInput(
                            occurred_at=now,
                            actor="operator",
                            action=action,
                            resource_type=resource_type,
                            resource_id=resource_id,
                            outcome=AuditOutcome.SUCCESS,
                            correlation_id=correlation_id,
                            revision=meta.revision,
                            changed_fields=("enabled",),
                            key_version_id=meta.key_version_id,
                        )
                    )
            except RevisionConflictError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                    revision=exc.actual_revision,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except RecordNotFoundError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                )
                raise AdminNotFoundError(str(exc), code="key_not_found") from exc
            except StorageError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc

            self._health_state.invalidate(prov)
            await self._apply_snapshot_and_trackers(candidate)
            return self._key_meta_view(meta, candidate.managed_keys)

    async def delete_provider_key(
        self,
        provider: str,
        alias: str,
        *,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        action = "key.delete"
        resource_type = "provider_key"
        resource_id = f"{provider}/{alias}"
        async with self._mutation_lock:
            try:
                prov = self._validate_provider(provider)
                key_alias = self._validate_alias(alias)
            except AdminBaseError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                )
                raise

            existing_records = await self._storage.configs.list_all()
            existing_keys = await self._storage.keys.list_metadata()
            remaining_keys = [
                k for k in existing_keys if not (k.provider == prov and k.alias == key_alias)
            ]
            target_exists = len(remaining_keys) != len(existing_keys)
            deleted_meta = next(
                (k for k in existing_keys if k.provider == prov and k.alias == key_alias),
                None,
            )
            now = _utc_now()

            if target_exists:
                try:
                    candidate = self._build_candidate(
                        revision=expected_revision + 1,
                        managed_records=existing_records,
                        managed_keys=remaining_keys,
                    )
                except ConfigError as exc:
                    await self._record_rejected(
                        action=action,
                        resource_type=resource_type,
                        resource_id=resource_id,
                        correlation_id=correlation_id,
                        reason_code="credential_in_use",
                    )
                    raise AdminConflictError(str(exc), code="credential_in_use") from exc
            else:
                candidate = self._get_snapshot()

            try:
                async with self._storage.transaction() as uow:
                    new_rev = await self._secret_store.delete_key(
                        prov,
                        key_alias,
                        expected_revision=expected_revision,
                        now=now,
                        uow=uow,
                    )
                    await uow.audit.append(
                        AuditEventInput(
                            occurred_at=now,
                            actor="operator",
                            action=action,
                            resource_type=resource_type,
                            resource_id=resource_id,
                            outcome=AuditOutcome.SUCCESS,
                            correlation_id=correlation_id,
                            revision=new_rev,
                            key_version_id=(deleted_meta.key_version_id if deleted_meta else None),
                        )
                    )
            except RevisionConflictError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                    revision=exc.actual_revision,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except RecordNotFoundError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                )
                raise AdminNotFoundError(str(exc), code="key_not_found") from exc
            except StorageError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc

            self._health_state.invalidate(prov)
            await self._apply_snapshot_and_trackers(candidate)
            return {
                "provider": prov,
                "alias": key_alias,
                "deleted": True,
                "revision": new_rev,
                "env_key_restored": self._env_key_exists(prov, key_alias),
            }

    async def rotate_key_ring_version(
        self,
        *,
        source_version_id: str | None,
        expected_revision: int,
        correlation_id: str,
    ) -> KeyVersionRotationResult:
        action = "keyring.rotate"
        resource_type = "key_ring"
        resource_id = source_version_id or "all"
        async with self._mutation_lock:
            now = _utc_now()
            try:
                async with self._storage.transaction() as uow:
                    result = await self._secret_store.rotate_key_version(
                        expected_revision=expected_revision,
                        source_version_id=source_version_id,
                        now=now,
                        uow=uow,
                    )
                    await uow.audit.append(
                        AuditEventInput(
                            occurred_at=now,
                            actor="operator",
                            action=action,
                            resource_type=resource_type,
                            resource_id=resource_id,
                            outcome=AuditOutcome.SUCCESS,
                            correlation_id=correlation_id,
                            revision=result.new_revision,
                            key_version_id=result.active_version_id,
                        )
                    )
            except RevisionConflictError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                    revision=exc.actual_revision,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except (KeyRotationError, KeyRingConfigError) as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                )
                raise AdminValidationError(str(exc), code=exc.code) from exc
            except StorageError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc

            if result.rotated_count > 0:
                records = await self._storage.configs.list_all()
                keys = await self._storage.keys.list_metadata()
                candidate = self._build_candidate(
                    revision=result.new_revision,
                    managed_records=records,
                    managed_keys=keys,
                )
                await self._apply_snapshot_and_trackers(candidate)
            return result

    async def upsert_model(
        self,
        model_id: str,
        model: ModelConfig,
        *,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        if model.id != model_id:
            await self._record_rejected(
                action="model.upsert",
                resource_type=ManagedResourceType.MODEL.value,
                resource_id=model_id,
                correlation_id=correlation_id,
                reason_code="model_id_mismatch",
            )
            raise AdminValidationError("Path model_id must match payload 'id'.")
        return await self._upsert_model_record(
            model,
            action="model.upsert",
            changed_fields=tuple(sorted(ModelConfig.model_fields.keys())),
            expected_revision=expected_revision,
            correlation_id=correlation_id,
        )

    async def update_model_capabilities(
        self,
        model_id: str,
        capabilities: Capabilities,
        *,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        snap = self._get_snapshot()
        existing = snap.config.model_by_id(model_id)
        if existing is None:
            await self._record_rejected(
                action="model.capabilities_update",
                resource_type=ManagedResourceType.MODEL.value,
                resource_id=model_id,
                correlation_id=correlation_id,
                reason_code="model_not_found",
            )
            raise AdminNotFoundError("Model was not found.", code="model_not_found")
        updated = existing.model_copy(update={"capabilities": capabilities})
        return await self._upsert_model_record(
            updated,
            action="model.capabilities_update",
            changed_fields=("capabilities",),
            expected_revision=expected_revision,
            correlation_id=correlation_id,
        )

    async def update_model_quota(
        self,
        model_id: str,
        quota: list[QuotaDimension],
        *,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        snap = self._get_snapshot()
        existing = snap.config.model_by_id(model_id)
        if existing is None:
            await self._record_rejected(
                action="quota.model_update",
                resource_type=ManagedResourceType.MODEL.value,
                resource_id=model_id,
                correlation_id=correlation_id,
                reason_code="model_not_found",
            )
            raise AdminNotFoundError("Model was not found.", code="model_not_found")
        updated = existing.model_copy(update={"quota": quota})
        return await self._upsert_model_record(
            updated,
            action="quota.model_update",
            changed_fields=("quota",),
            expected_revision=expected_revision,
            correlation_id=correlation_id,
        )

    async def update_model_cooldown(
        self,
        model_id: str,
        cooldown_seconds: float,
        *,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        if cooldown_seconds <= 0:
            raise AdminValidationError("cooldown_seconds must be positive.")
        snap = self._get_snapshot()
        existing = snap.config.model_by_id(model_id)
        if existing is None:
            await self._record_rejected(
                action="cooldown.model_update",
                resource_type=ManagedResourceType.MODEL.value,
                resource_id=model_id,
                correlation_id=correlation_id,
                reason_code="model_not_found",
            )
            raise AdminNotFoundError("Model was not found.", code="model_not_found")
        updated = existing.model_copy(update={"cooldown_seconds": cooldown_seconds})
        return await self._upsert_model_record(
            updated,
            action="cooldown.model_update",
            changed_fields=("cooldown_seconds",),
            expected_revision=expected_revision,
            correlation_id=correlation_id,
        )

    async def _upsert_model_record(
        self,
        model: ModelConfig,
        *,
        action: str,
        changed_fields: tuple[str, ...],
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        resource_type = ManagedResourceType.MODEL.value
        async with self._mutation_lock:
            existing_records = await self._storage.configs.list_all()
            existing_keys = await self._storage.keys.list_metadata()
            now = _utc_now()
            payload = model.model_dump(mode="json")
            simulated = [
                r
                for r in existing_records
                if not (r.resource_type == resource_type and r.resource_key == model.id)
            ]
            simulated.append(
                ManagedConfigRecord(
                    resource_type=resource_type,
                    resource_key=model.id,
                    value=payload,
                    revision=expected_revision + 1,
                    created_at=now,
                    updated_at=now,
                )
            )
            try:
                candidate = self._build_candidate(
                    revision=expected_revision + 1,
                    managed_records=simulated,
                    managed_keys=existing_keys,
                )
            except ConfigError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=model.id,
                    correlation_id=correlation_id,
                    reason_code="validation_error",
                    changed_fields=changed_fields,
                )
                raise AdminValidationError(str(exc)) from exc

            try:
                async with self._storage.transaction() as uow:
                    rec = await uow.configs.upsert(
                        resource_type=resource_type,
                        resource_key=model.id,
                        value=payload,
                        expected_revision=expected_revision,
                        now=now,
                    )
                    await uow.audit.append(
                        AuditEventInput(
                            occurred_at=now,
                            actor="operator",
                            action=action,
                            resource_type=resource_type,
                            resource_id=model.id,
                            outcome=AuditOutcome.SUCCESS,
                            correlation_id=correlation_id,
                            revision=rec.revision,
                            changed_fields=changed_fields,
                        )
                    )
            except RevisionConflictError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=model.id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                    revision=exc.actual_revision,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except StorageError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc

            await self._apply_snapshot_and_trackers(candidate)
            updated_model = candidate.config.model_by_id(model.id)
            assert updated_model is not None
            return self._model_view(updated_model, rec)

    async def delete_model_override(
        self,
        model_id: str,
        *,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        action = "model.delete"
        resource_type = ManagedResourceType.MODEL.value
        async with self._mutation_lock:
            existing_records = await self._storage.configs.list_all()
            existing_keys = await self._storage.keys.list_metadata()
            remaining = [
                r
                for r in existing_records
                if not (r.resource_type == resource_type and r.resource_key == model_id)
            ]
            if len(remaining) == len(existing_records):
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=model_id,
                    correlation_id=correlation_id,
                    reason_code="model_not_found",
                )
                raise AdminNotFoundError(
                    "Managed model override was not found.",
                    code="model_not_found",
                )

            now = _utc_now()
            try:
                candidate = self._build_candidate(
                    revision=expected_revision + 1,
                    managed_records=remaining,
                    managed_keys=existing_keys,
                )
            except ConfigError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=model_id,
                    correlation_id=correlation_id,
                    reason_code="conflict",
                )
                raise AdminConflictError(str(exc)) from exc

            try:
                async with self._storage.transaction() as uow:
                    new_rev = await uow.configs.delete(
                        resource_type=resource_type,
                        resource_key=model_id,
                        expected_revision=expected_revision,
                        now=now,
                    )
                    await uow.audit.append(
                        AuditEventInput(
                            occurred_at=now,
                            actor="operator",
                            action=action,
                            resource_type=resource_type,
                            resource_id=model_id,
                            outcome=AuditOutcome.SUCCESS,
                            correlation_id=correlation_id,
                            revision=new_rev,
                        )
                    )
            except RevisionConflictError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id=model_id,
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                    revision=exc.actual_revision,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except StorageError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc

            await self._apply_snapshot_and_trackers(candidate)
            return {
                "id": model_id,
                "deleted": True,
                "revision": new_rev,
                "restored_from_base": candidate.config.model_by_id(model_id) is not None,
            }

    async def update_routing_weights(
        self,
        *,
        weights: RoutingWeights,
        latency_ceiling_ms: int | None,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        action = "routing.weights_update"
        resource_type = ManagedResourceType.ROUTING_POLICY.value
        async with self._mutation_lock:
            snap = self._get_snapshot()
            ceiling = (
                latency_ceiling_ms
                if latency_ceiling_ms is not None
                else (snap.config.routing.latency_ceiling_ms if snap.config.routing else 5000)
            )
            try:
                routing = RoutingConfig(weights=weights, latency_ceiling_ms=ceiling)
            except ValidationError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type=resource_type,
                    resource_id="default",
                    correlation_id=correlation_id,
                    reason_code="validation_error",
                )
                raise AdminValidationError(_format_pydantic_error(exc)) from exc

            changed_fields = (
                ("weights",) if latency_ceiling_ms is None else ("weights", "latency_ceiling_ms")
            )
            rec = await self._upsert_policy_record(
                resource_type=resource_type,
                resource_key="default",
                value=routing.model_dump(mode="json"),
                action=action,
                changed_fields=changed_fields,
                expected_revision=expected_revision,
                correlation_id=correlation_id,
            )
            return {
                "revision": rec.revision,
                "enabled": True,
                "weights": routing.weights.model_dump(mode="json"),
                "latency_ceiling_ms": routing.latency_ceiling_ms,
            }

    async def update_routing_fallbacks(
        self,
        *,
        fallbacks: Mapping[str, list[str]],
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        action = "routing.fallbacks_update"
        resource_type = ManagedResourceType.MODEL.value
        async with self._mutation_lock:
            snap = self._get_snapshot()
            existing_records = await self._storage.configs.list_all()
            existing_keys = await self._storage.keys.list_metadata()
            now = _utc_now()

            updates: dict[str, dict[str, Any]] = {}
            for model_id, fb_list in fallbacks.items():
                model = snap.config.model_by_id(model_id)
                if model is None:
                    await self._record_rejected(
                        action=action,
                        resource_type="routing_policy",
                        resource_id=model_id,
                        correlation_id=correlation_id,
                        reason_code="model_not_found",
                    )
                    raise AdminNotFoundError("Model was not found.", code="model_not_found")
                try:
                    updated_model = model.model_copy(update={"fallback_models": list(fb_list)})
                    validated = ModelConfig.model_validate(updated_model.model_dump(mode="python"))
                except ValidationError as exc:
                    await self._record_rejected(
                        action=action,
                        resource_type="routing_policy",
                        resource_id=model_id,
                        correlation_id=correlation_id,
                        reason_code="validation_error",
                    )
                    raise AdminValidationError(_format_pydantic_error(exc)) from exc
                updates[model_id] = validated.model_dump(mode="json")

            simulated = [
                r
                for r in existing_records
                if not (r.resource_type == resource_type and r.resource_key in updates)
            ]
            for model_id, payload in updates.items():
                simulated.append(
                    ManagedConfigRecord(
                        resource_type=resource_type,
                        resource_key=model_id,
                        value=payload,
                        revision=expected_revision + 1,
                        created_at=now,
                        updated_at=now,
                    )
                )
            try:
                candidate = self._build_candidate(
                    revision=expected_revision + 1,
                    managed_records=simulated,
                    managed_keys=existing_keys,
                )
            except ConfigError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type="routing_policy",
                    resource_id="fallbacks",
                    correlation_id=correlation_id,
                    reason_code="validation_error",
                )
                raise AdminValidationError(str(exc)) from exc

            try:
                async with self._storage.transaction() as uow:
                    recs = await uow.configs.upsert_many(
                        records=[
                            (resource_type, model_id, payload)
                            for model_id, payload in updates.items()
                        ],
                        expected_revision=expected_revision,
                        now=now,
                    )
                    cur_rev = recs[-1].revision if recs else expected_revision
                    await uow.audit.append(
                        AuditEventInput(
                            occurred_at=now,
                            actor="operator",
                            action=action,
                            resource_type="routing_policy",
                            resource_id="fallbacks",
                            outcome=AuditOutcome.SUCCESS,
                            correlation_id=correlation_id,
                            revision=cur_rev,
                            changed_fields=("fallback_models",),
                        )
                    )
            except RevisionConflictError as exc:
                await self._record_rejected(
                    action=action,
                    resource_type="routing_policy",
                    resource_id="fallbacks",
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                    revision=exc.actual_revision,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except StorageError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc

            await self._apply_snapshot_and_trackers(candidate)
            return {
                "revision": cur_rev,
                "fallbacks": {m.id: list(m.fallback_models) for m in candidate.config.models},
            }

    async def update_quota_policy(
        self,
        policy: QuotaConfig,
        *,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        async with self._mutation_lock:
            rec = await self._upsert_policy_record(
                resource_type=ManagedResourceType.QUOTA_POLICY.value,
                resource_key="default",
                value=policy.model_dump(mode="json"),
                action="quota.policy_update",
                changed_fields=("estimation_safety_margin", "output_token_assumption"),
                expected_revision=expected_revision,
                correlation_id=correlation_id,
            )
            return {"revision": rec.revision, "policy": policy.model_dump(mode="json")}

    async def update_cooldown_policy(
        self,
        *,
        max_cooldown_seconds: float,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        if max_cooldown_seconds <= 0:
            raise AdminValidationError("max_cooldown_seconds must be positive.")
        async with self._mutation_lock:
            rec = await self._upsert_policy_record(
                resource_type=ManagedResourceType.COOLDOWN_POLICY.value,
                resource_key="default",
                value={"max_cooldown_seconds": max_cooldown_seconds},
                action="cooldown.policy_update",
                changed_fields=("max_cooldown_seconds",),
                expected_revision=expected_revision,
                correlation_id=correlation_id,
            )
            return {"revision": rec.revision, "max_cooldown_seconds": max_cooldown_seconds}

    async def clear_active_cooldown(
        self,
        provider: str,
        model_id: str,
        *,
        expected_revision: int,
        correlation_id: str,
    ) -> dict[str, Any]:
        async with self._mutation_lock:
            try:
                prov = self._validate_provider(provider)
            except AdminBaseError as exc:
                await self._record_rejected(
                    action="cooldown.clear",
                    resource_type="cooldown",
                    resource_id=f"{provider}/{model_id}",
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                )
                raise
            now = _utc_now()
            try:
                async with self._storage.transaction() as uow:
                    new_rev = await uow.configs.advance_revision(
                        expected_revision=expected_revision,
                        updated_at=now,
                    )
                    await uow.audit.append(
                        AuditEventInput(
                            occurred_at=now,
                            actor="operator",
                            action="cooldown.clear",
                            resource_type="cooldown",
                            resource_id=f"{prov}/{model_id}",
                            outcome=AuditOutcome.SUCCESS,
                            correlation_id=correlation_id,
                            revision=new_rev,
                        )
                    )
            except RevisionConflictError as exc:
                await self._record_rejected(
                    action="cooldown.clear",
                    resource_type="cooldown",
                    resource_id=f"{prov}/{model_id}",
                    correlation_id=correlation_id,
                    reason_code=exc.code,
                    revision=exc.actual_revision,
                )
                raise AdminConflictError(str(exc), code=exc.code) from exc
            except StorageError as exc:
                raise AdminUnavailableError(str(exc), code=exc.code) from exc
            await self._cooldown.clear(prov, model_id)
            return {
                "provider": prov,
                "model_id": model_id,
                "cleared": True,
                "revision": new_rev,
            }

    async def _upsert_policy_record(
        self,
        *,
        resource_type: str,
        resource_key: str,
        value: Mapping[str, Any],
        action: str,
        changed_fields: tuple[str, ...],
        expected_revision: int,
        correlation_id: str,
    ) -> ManagedConfigRecord:
        existing_records = await self._storage.configs.list_all()
        existing_keys = await self._storage.keys.list_metadata()
        now = _utc_now()
        simulated = [
            r
            for r in existing_records
            if not (r.resource_type == resource_type and r.resource_key == resource_key)
        ]
        simulated.append(
            ManagedConfigRecord(
                resource_type=resource_type,
                resource_key=resource_key,
                value=dict(value),
                revision=expected_revision + 1,
                created_at=now,
                updated_at=now,
            )
        )
        try:
            candidate = self._build_candidate(
                revision=expected_revision + 1,
                managed_records=simulated,
                managed_keys=existing_keys,
            )
        except ConfigError as exc:
            await self._record_rejected(
                action=action,
                resource_type=resource_type,
                resource_id=resource_key,
                correlation_id=correlation_id,
                reason_code="validation_error",
                changed_fields=changed_fields,
            )
            raise AdminValidationError(str(exc)) from exc

        try:
            async with self._storage.transaction() as uow:
                rec = await uow.configs.upsert(
                    resource_type=resource_type,
                    resource_key=resource_key,
                    value=value,
                    expected_revision=expected_revision,
                    now=now,
                )
                await uow.audit.append(
                    AuditEventInput(
                        occurred_at=now,
                        actor="operator",
                        action=action,
                        resource_type=resource_type,
                        resource_id=resource_key,
                        outcome=AuditOutcome.SUCCESS,
                        correlation_id=correlation_id,
                        revision=rec.revision,
                        changed_fields=changed_fields,
                    )
                )
        except RevisionConflictError as exc:
            await self._record_rejected(
                action=action,
                resource_type=resource_type,
                resource_id=resource_key,
                correlation_id=correlation_id,
                reason_code=exc.code,
                revision=exc.actual_revision,
            )
            raise AdminConflictError(str(exc), code=exc.code) from exc
        except StorageError as exc:
            raise AdminUnavailableError(str(exc), code=exc.code) from exc

        await self._apply_snapshot_and_trackers(candidate)
        return rec

    def _key_meta_view(
        self,
        meta: ProviderKeyMetadata,
        managed_map: Mapping[tuple[str, str], ProviderKeyMetadata],
    ) -> dict[str, Any]:
        return {
            "provider": meta.provider,
            "alias": meta.alias,
            "source": self._key_source(meta.provider, meta.alias, managed_map),
            "enabled": meta.enabled,
            "schema_version": meta.schema_version,
            "key_version_id": meta.key_version_id,
            "revision": meta.revision,
            "created_at": meta.created_at,
            "updated_at": meta.updated_at,
        }
