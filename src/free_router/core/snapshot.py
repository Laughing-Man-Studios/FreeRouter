"""Immutable runtime configuration snapshots and overlay merging (M6, Issue #29)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from free_router.core.config import Config, ConfigError, ModelConfig, RoutingConfig
from free_router.core.dispatch import Dispatcher
from free_router.keys.manager import KeyManager
from free_router.providers.base import ProviderRegistry, supported_providers
from free_router.providers.pacing import ProviderPacer
from free_router.providers.templates import BUILTIN_CUSTOM_PROVIDERS, ProviderTemplate
from free_router.quota.breaker import ContextBreaker
from free_router.quota.cooldown import CooldownManager
from free_router.quota.dimensions import QuotaDimension
from free_router.quota.tracker import QuotaTracker
from free_router.storage.models import (
    ManagedConfigRecord,
    ManagedResourceType,
    ProviderKeyMetadata,
)

if TYPE_CHECKING:
    from free_router.core.telemetry import TelemetryRecorder
    from free_router.keys.store import SecretStore

__all__ = [
    "ProviderPolicy",
    "RuntimeSnapshot",
    "build_candidate_snapshot",
    "build_effective_config",
    "build_provider_registry",
]


class ProviderPolicy(BaseModel):
    """Managed provider-level runtime toggle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True


@dataclass(frozen=True, slots=True)
class RuntimeSnapshot:
    """Immutable view of active configuration, key metadata, and dispatcher.

    A request captures one ``RuntimeSnapshot`` reference at entry and uses it
    throughout, so concurrent Admin mutations never alter an in-flight request.
    Provider-key ciphertext is never cached here; dispatch decrypts on demand.
    """

    revision: int
    config: Config
    providers: Mapping[str, ProviderPolicy]
    managed_keys: Mapping[tuple[str, str], ProviderKeyMetadata]
    dispatcher: Dispatcher
    published_at: datetime
    provider_registry: ProviderRegistry = ProviderRegistry()

    def is_provider_enabled(self, provider: str) -> bool:
        """Return ``True`` unless an explicit managed override disables ``provider``."""
        policy = self.providers.get(provider)
        return True if policy is None else policy.enabled


def build_provider_registry(records: Sequence[ManagedConfigRecord]) -> ProviderRegistry:
    """Build an immutable :class:`ProviderRegistry` from managed template snapshots."""
    templates: dict[str, ProviderTemplate] = {}
    for rec in records:
        if rec.resource_type != ManagedResourceType.PROVIDER_TEMPLATE.value:
            continue
        try:
            tpl = ProviderTemplate.model_validate(rec.value)
        except ValidationError as exc:
            raise ConfigError(
                f"Invalid managed provider template snapshot for '{rec.resource_key}'."
            ) from exc
        if tpl.protocol != "openai_compatible":
            raise ConfigError(
                f"Managed provider template '{rec.resource_key}' must use "
                "protocol='openai_compatible'."
            )
        if tpl.name != rec.resource_key:
            raise ConfigError(
                f"Managed provider template key '{rec.resource_key}' does not match "
                f"template name '{tpl.name}'."
            )
        if tpl.name in BUILTIN_CUSTOM_PROVIDERS:
            raise ConfigError(
                f"Managed provider template '{tpl.name}' collides with a built-in provider."
            )
        templates[tpl.name] = tpl
    return ProviderRegistry(templates=MappingProxyType(templates))


def build_effective_config(
    base_config: Config,
    records: Sequence[ManagedConfigRecord],
) -> tuple[Config, dict[str, ProviderPolicy]]:
    """Merge ``config.yaml`` defaults with managed overrides and validate."""
    data: dict[str, Any] = base_config.model_dump(mode="python")
    providers: dict[str, ProviderPolicy] = {}

    model_map: dict[str, dict[str, Any]] = {str(m["id"]): dict(m) for m in data.get("models", [])}
    model_order: list[str] = [str(m["id"]) for m in data.get("models", [])]

    for rec in records:
        rtype = rec.resource_type
        if rtype == ManagedResourceType.PROVIDER.value:
            try:
                providers[rec.resource_key] = ProviderPolicy.model_validate(rec.value)
            except ValidationError as exc:
                raise ConfigError(
                    f"Invalid managed provider policy for '{rec.resource_key}'."
                ) from exc
        elif rtype == ManagedResourceType.MODEL.value:
            try:
                validated_model = ModelConfig.model_validate(rec.value)
            except ValidationError as exc:
                raise ConfigError(
                    f"Invalid managed model configuration for '{rec.resource_key}'."
                ) from exc
            if validated_model.id != rec.resource_key:
                raise ConfigError(
                    f"Managed model key '{rec.resource_key}' does not match "
                    f"model id '{validated_model.id}'."
                )
            dumped = validated_model.model_dump(mode="python")
            if validated_model.id not in model_map:
                model_order.append(validated_model.id)
            model_map[validated_model.id] = dumped
        elif rtype == ManagedResourceType.ROUTING_POLICY.value and rec.resource_key == "default":
            try:
                routing = RoutingConfig.model_validate(rec.value)
            except ValidationError as exc:
                raise ConfigError("Invalid managed routing policy.") from exc
            data["routing"] = routing.model_dump(mode="python")
        elif rtype == ManagedResourceType.QUOTA_POLICY.value and rec.resource_key == "default":
            data["quota"] = dict(rec.value)
        elif rtype == ManagedResourceType.COOLDOWN_POLICY.value and rec.resource_key == "default":
            if "max_cooldown_seconds" not in rec.value:
                raise ConfigError(
                    "Invalid managed cooldown policy: 'max_cooldown_seconds' is required."
                )
            data["max_cooldown_seconds"] = rec.value["max_cooldown_seconds"]

    data["models"] = [model_map[mid] for mid in model_order]

    try:
        effective = Config.model_validate(data)
    except ValidationError as exc:
        raise ConfigError("Invalid effective configuration.") from exc

    effective._config_mtime = base_config.config_mtime

    registry = build_provider_registry(records)
    supported = supported_providers(registry)
    for model in effective.models:
        if model.provider not in supported:
            raise ConfigError(
                f"Model '{model.id}' references unsupported provider '{model.provider}'. "
                f"Supported providers: {', '.join(sorted(supported))}."
            )

    if effective.routing is not None and not any(m.routing is not None for m in effective.models):
        raise ConfigError(
            "Routing policy is configured, but no model declares routing priors. "
            "At least one model must configure 'routing' priors."
        )

    return effective, providers


def build_candidate_snapshot(
    *,
    revision: int,
    base_config: Config,
    managed_records: Sequence[ManagedConfigRecord],
    managed_keys: Sequence[ProviderKeyMetadata],
    secret_store: SecretStore,
    quota: QuotaTracker,
    cooldown: CooldownManager,
    breaker: ContextBreaker,
    http_client: httpx.AsyncClient,
    telemetry: TelemetryRecorder | None = None,
    previous_key_manager: KeyManager | None = None,
    pacer: ProviderPacer | None = None,
) -> RuntimeSnapshot:
    """Validate and construct an immutable candidate :class:`RuntimeSnapshot`.

    Does not mutate live state on the shared trackers or previous snapshot.
    """
    provider_registry = build_provider_registry(managed_records)
    effective_config, providers = build_effective_config(base_config, managed_records)
    managed_key_map: dict[tuple[str, str], ProviderKeyMetadata] = {
        (rec.provider, rec.alias): rec for rec in managed_keys
    }
    managed_overrides: dict[tuple[str, str], bool] = {
        pair: rec.enabled for pair, rec in managed_key_map.items()
    }
    material = effective_config.resolve_key_material(managed_pairs=managed_overrides.keys())

    key_manager = KeyManager(
        material,
        secret_store=secret_store,
        managed_overrides=managed_overrides,
    )
    if previous_key_manager is not None:
        seq, ordinals = previous_key_manager.snapshot_lru_state()
        key_manager.restore_lru_state(seq, ordinals)

    dispatcher = Dispatcher(
        key_manager=key_manager,
        quota=quota,
        cooldown=cooldown,
        breaker=breaker,
        http_client=http_client,
        max_attempts=effective_config.dispatch.max_attempts,
        attempt_budget_seconds=effective_config.dispatch.attempt_budget_seconds,
        backoff_seconds=effective_config.dispatch.backoff_seconds,
        telemetry=telemetry,
        provider_registry=provider_registry,
        pacer=pacer,
    )
    return RuntimeSnapshot(
        revision=revision,
        config=effective_config,
        providers=MappingProxyType(providers),
        managed_keys=MappingProxyType(managed_key_map),
        dispatcher=dispatcher,
        published_at=datetime.now(UTC),
        provider_registry=provider_registry,
    )


def dimensions_from_config(config: Config) -> dict[tuple[str, str], tuple[QuotaDimension, ...]]:
    """Extract per-``(provider, provider_id)`` quota dimensions from ``config``."""
    return {(entry.provider, entry.provider_id): tuple(entry.quota) for entry in config.models}


def cooldown_durations_from_config(config: Config) -> dict[tuple[str, str], float]:
    """Extract per-``(provider, provider_id)`` cooldown durations from ``config``."""
    return {(entry.provider, entry.provider_id): entry.cooldown_seconds for entry in config.models}
