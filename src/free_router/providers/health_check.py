"""Explicit, staged provider health check runner and process-local gate state (M7, ADR-0019).

Probes are strictly operator-triggered (never run at startup or during ``/health``),
reuse the real adapter and shared :class:`ProviderPacer`, enforce strict $0
free-tier targets, never leak secret material or upstream response bodies, and
never enable a provider automatically.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

import httpx
from pydantic import SecretStr

from free_router.core.config import key_env_var
from free_router.core.exceptions import (
    ProviderAuthError,
    ProviderRateLimitError,
    ProviderServerError,
    ProviderTimeoutError,
    ProviderValidationError,
    RouterBaseError,
)
from free_router.core.normalization import NormalizedRequest
from free_router.keys.errors import KeyCryptoError, ManagedKeyDisabledError, ManagedKeyNotFoundError
from free_router.providers.base import build_adapter
from free_router.providers.openai_compat import OpenAICompatibleAdapter
from free_router.providers.pacing import ProviderPacer
from free_router.providers.templates import ProviderTemplate

if TYPE_CHECKING:
    from free_router.core.snapshot import RuntimeSnapshot

__all__ = [
    "HealthCheckPassRecord",
    "HealthCheckReport",
    "HealthCheckStage",
    "HealthCheckState",
    "OverallStatus",
    "StageStatus",
    "key_metadata_fingerprint",
    "run_health_check",
]

StageStatus = Literal["pass", "fail", "warn", "skipped"]
OverallStatus = Literal["pass", "fail", "warn"]


@dataclass(frozen=True, slots=True)
class HealthCheckStage:
    """Result of one ordered health check stage (secret-free)."""

    name: str
    status: StageStatus
    latency_ms: float | None = None
    error_category: str | None = None
    retry_after_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "latency_ms": self.latency_ms,
            "error_category": self.error_category,
            "retry_after_seconds": self.retry_after_seconds,
        }


@dataclass(frozen=True, slots=True)
class HealthCheckReport:
    """Structured, secret-free report returned by the health check runner."""

    provider: str
    model_id: str | None
    key_alias: str | None
    checked_at: str
    overall_status: OverallStatus
    gating_eligible: bool
    quota_spent_free_tier: bool
    stages: tuple[HealthCheckStage, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model_id": self.model_id,
            "key_alias": self.key_alias,
            "checked_at": self.checked_at,
            "overall_status": self.overall_status,
            "gating_eligible": self.gating_eligible,
            "quota_spent_free_tier": self.quota_spent_free_tier,
            "stages": [stage.to_dict() for stage in self.stages],
        }

    def summary(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "gating_eligible": self.gating_eligible,
            "checked_at": self.checked_at,
            "model_id": self.model_id,
            "key_alias": self.key_alias,
        }


@dataclass(frozen=True, slots=True)
class HealthCheckPassRecord:
    """Process-local pass authorizing enablement of a disabled provider."""

    provider: str
    definition_identity: str
    key_fingerprint: str
    checked_at: str


class HealthCheckState:
    """In-memory, process-local health check reports and enablement passes."""

    def __init__(self) -> None:
        self._reports: dict[str, HealthCheckReport] = {}
        self._passes: dict[str, HealthCheckPassRecord] = {}

    def record(
        self,
        report: HealthCheckReport,
        *,
        definition_identity: str,
        key_fingerprint: str,
    ) -> None:
        self._reports[report.provider] = report
        if report.gating_eligible:
            self._passes[report.provider] = HealthCheckPassRecord(
                provider=report.provider,
                definition_identity=definition_identity,
                key_fingerprint=key_fingerprint,
                checked_at=report.checked_at,
            )
        else:
            self._passes.pop(report.provider, None)

    def invalidate(self, provider: str) -> None:
        """Clear any stored pass record for ``provider``."""
        self._passes.pop(provider, None)

    def has_valid_pass(
        self,
        provider: str,
        *,
        definition_identity: str,
        key_fingerprint: str,
    ) -> bool:
        rec = self._passes.get(provider)
        if rec is None:
            return False
        return (
            rec.definition_identity == definition_identity
            and rec.key_fingerprint == key_fingerprint
        )

    def summary_for(self, provider: str) -> dict[str, Any] | None:
        report = self._reports.get(provider)
        if report is None:
            return None
        return report.summary()


def key_metadata_fingerprint(provider: str, snapshot: RuntimeSnapshot) -> str:
    """Hash secret-free key metadata state for ``provider`` (never secret values)."""
    managed = sorted(
        (
            meta.alias,
            meta.enabled,
            meta.key_version_id,
            meta.revision,
        )
        for (prov, _alias), meta in snapshot.managed_keys.items()
        if prov == provider
    )
    aliases: set[str] = {alias for p, alias in snapshot.managed_keys if p == provider}
    for model in snapshot.config.models:
        if model.provider == provider:
            aliases.update(model.key_aliases)
    env_present = sorted(
        alias for alias in aliases if bool(os.environ.get(key_env_var(provider, alias)))
    )
    payload = json.dumps(
        {"managed": managed, "env_present": env_present},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _error_category_and_retry(exc: BaseException) -> tuple[str, float | None]:
    if isinstance(exc, ProviderRateLimitError):
        return "rate_limit", exc.retry_after
    if isinstance(exc, ProviderAuthError):
        return "auth_error", None
    if isinstance(exc, ProviderValidationError):
        return ("context_length" if exc.context_length else "invalid_request"), None
    if isinstance(exc, ProviderTimeoutError):
        return "timeout", None
    if isinstance(exc, ProviderServerError):
        return exc.failure_kind or "server_error", None
    if isinstance(exc, RouterBaseError):
        return exc.code, None
    return type(exc).__name__, None


def _elapsed_ms(started: float) -> float:
    return round((time.monotonic() - started) * 1000.0, 2)


async def run_health_check(
    *,
    provider: str,
    snapshot: RuntimeSnapshot,
    http_client: httpx.AsyncClient,
    pacer: ProviderPacer | None = None,
    model_id: str | None = None,
    key_alias: str | None = None,
    check_models_list: bool = False,
    check_completion: bool = True,
    check_streaming: bool = False,
    check_tools: bool = False,
    bypass_cooldown: bool = False,
) -> HealthCheckReport:
    """Execute ordered health check stages for ``provider`` without leaking secrets."""
    checked_at = datetime.now(UTC).isoformat()
    quota_spent = False
    stages: list[HealthCheckStage] = []

    target_model = snapshot.config.model_by_id(model_id) if model_id is not None else None
    provider_model_id = target_model.provider_id if target_model is not None else None

    def _skip(name: str, reason: str | None = None) -> None:
        stages.append(HealthCheckStage(name=name, status="skipped", error_category=reason))

    def _finalize() -> HealthCheckReport:
        executed_failed = any(s.status == "fail" for s in stages)
        if executed_failed:
            overall: OverallStatus = "fail"
        else:
            by_name = {s.name: s for s in stages}
            mandatory_ok = (
                by_name.get("template_valid") is not None
                and by_name["template_valid"].status == "pass"
                and by_name.get("credentials_present") is not None
                and by_name["credentials_present"].status == "pass"
                and by_name.get("unary_completion") is not None
                and by_name["unary_completion"].status == "pass"
            )
            requested_ok = True
            if check_models_list and by_name["connectivity_models_list"].status != "pass":
                requested_ok = False
            if check_streaming and by_name["streaming"].status != "pass":
                requested_ok = False
            if check_tools and by_name["tool_calling"].status != "pass":
                requested_ok = False
            overall = "pass" if (mandatory_ok and requested_ok) else "warn"
        return HealthCheckReport(
            provider=provider,
            model_id=model_id,
            key_alias=resolved_alias,
            checked_at=checked_at,
            overall_status=overall,
            gating_eligible=(overall == "pass"),
            quota_spent_free_tier=quota_spent,
            stages=tuple(stages),
        )

    resolved_alias: str | None = key_alias

    # Stage 1: template_valid (0 quota cost)
    t0 = time.monotonic()
    template = snapshot.provider_registry.templates.get(provider)
    try:
        if template is not None:
            ProviderTemplate.model_validate(template.model_dump(mode="python"))
        stages.append(
            HealthCheckStage(name="template_valid", status="pass", latency_ms=_elapsed_ms(t0))
        )
    except Exception as exc:
        cat, _ = _error_category_and_retry(exc)
        stages.append(
            HealthCheckStage(
                name="template_valid",
                status="fail",
                latency_ms=_elapsed_ms(t0),
                error_category=cat,
            )
        )
        for name in (
            "credentials_present",
            "connectivity_models_list",
            "unary_completion",
            "streaming",
            "tool_calling",
        ):
            _skip(name, "prerequisite_failed")
        return _finalize()

    # Stage 2: credentials_present (0 quota cost)
    t0 = time.monotonic()
    key_manager = snapshot.dispatcher.key_manager
    resolved_key = None
    try:
        if target_model is not None:
            lookup_model_id = target_model.provider_id
            candidate_aliases = (
                [key_alias] if key_alias is not None else list(target_model.key_aliases)
            )
            last_exc: Exception | None = None
            for alias in candidate_aliases:
                pool_key = key_manager.lookup_key(provider, lookup_model_id, alias)
                if pool_key is None:
                    continue
                try:
                    resolved_key = await key_manager.resolve_key(pool_key)
                    resolved_alias = resolved_key.alias
                    break
                except (ManagedKeyDisabledError, ManagedKeyNotFoundError, KeyCryptoError) as exc:
                    last_exc = exc
                    continue
        else:
            if key_alias is not None:
                candidate_aliases = [key_alias]
            else:
                model_aliases = {
                    alias
                    for model in snapshot.config.models
                    if model.provider == provider
                    for alias in model.key_aliases
                }
                managed_aliases = {alias for p, alias in snapshot.managed_keys if p == provider}
                candidate_aliases = sorted(model_aliases | managed_aliases) or ["primary"]

            last_exc = None
            for alias in candidate_aliases:
                try:
                    resolved_key = await key_manager.resolve_provider_key(provider, alias)
                except (ManagedKeyDisabledError, ManagedKeyNotFoundError, KeyCryptoError) as exc:
                    last_exc = exc
                    continue
                if resolved_key is not None:
                    resolved_alias = resolved_key.alias
                    break
                # Newly registered template providers with no models yet may only
                # have an environment key set; skip if a managed key record exists
                # (already handled above by resolve_provider_key).
                if (provider, alias) not in snapshot.managed_keys:
                    raw_env = os.environ.get(key_env_var(provider, alias))
                    if raw_env and raw_env.strip():
                        from free_router.keys.manager import KeyRef

                        resolved_key = KeyRef(
                            alias=alias,
                            provider=provider,
                            model_id="",
                            secret=SecretStr(raw_env.strip()),
                        )
                        resolved_alias = alias
                        break
        if resolved_key is None:
            cat = "credentials_missing" if last_exc is None else type(last_exc).__name__
            stages.append(
                HealthCheckStage(
                    name="credentials_present",
                    status="fail",
                    latency_ms=_elapsed_ms(t0),
                    error_category=cat,
                )
            )
            for name in (
                "connectivity_models_list",
                "unary_completion",
                "streaming",
                "tool_calling",
            ):
                _skip(name, "prerequisite_failed")
            return _finalize()
        stages.append(
            HealthCheckStage(
                name="credentials_present",
                status="pass",
                latency_ms=_elapsed_ms(t0),
            )
        )
    except Exception as exc:
        cat, _ = _error_category_and_retry(exc)
        stages.append(
            HealthCheckStage(
                name="credentials_present",
                status="fail",
                latency_ms=_elapsed_ms(t0),
                error_category=cat,
            )
        )
        for name in (
            "connectivity_models_list",
            "unary_completion",
            "streaming",
            "tool_calling",
        ):
            _skip(name, "prerequisite_failed")
        return _finalize()

    adapter = build_adapter(
        provider,
        http_client,
        registry=snapshot.provider_registry,
        pacer=pacer,
    )

    # Stage 3: connectivity_models_list (optional, 0 completion-token cost)
    if (
        check_models_list
        and isinstance(adapter, OpenAICompatibleAdapter)
        and adapter.template.models_path
    ):
        t0 = time.monotonic()
        try:
            await adapter.list_models(resolved_key)
            stages.append(
                HealthCheckStage(
                    name="connectivity_models_list",
                    status="pass",
                    latency_ms=_elapsed_ms(t0),
                )
            )
        except Exception as exc:
            cat, retry_after = _error_category_and_retry(exc)
            stages.append(
                HealthCheckStage(
                    name="connectivity_models_list",
                    status="fail",
                    latency_ms=_elapsed_ms(t0),
                    error_category=cat,
                    retry_after_seconds=retry_after,
                )
            )
            for name in ("unary_completion", "streaming", "tool_calling"):
                _skip(name, "prerequisite_failed")
            return _finalize()
    else:
        _skip("connectivity_models_list")

    # Cooldown gate for completion/streaming/tool probes unless bypass_cooldown=True.
    any_completion_requested = check_completion or check_streaming or check_tools
    if (
        any_completion_requested
        and not bypass_cooldown
        and provider_model_id is not None
        and snapshot.dispatcher.cooldown.is_cooling(provider, provider_model_id)
    ):
        for name in ("unary_completion", "streaming", "tool_calling"):
            _skip(name, "cooldown_active")
        return _finalize()

    if not any_completion_requested or provider_model_id is None:
        for name in ("unary_completion", "streaming", "tool_calling"):
            _skip(name)
        return _finalize()

    # Stage 4: unary_completion
    if check_completion:
        t0 = time.monotonic()
        probe_req = NormalizedRequest(
            model=model_id or provider_model_id,
            messages=[{"role": "user", "content": "Reply with ok."}],
            stream=False,
        )
        quota_spent = True
        try:
            await adapter.chat_completion(probe_req, provider_model_id, resolved_key)
            stages.append(
                HealthCheckStage(
                    name="unary_completion",
                    status="pass",
                    latency_ms=_elapsed_ms(t0),
                )
            )
        except Exception as exc:
            cat, retry_after = _error_category_and_retry(exc)
            stages.append(
                HealthCheckStage(
                    name="unary_completion",
                    status="fail",
                    latency_ms=_elapsed_ms(t0),
                    error_category=cat,
                    retry_after_seconds=retry_after,
                )
            )
            _skip("streaming", "prerequisite_failed")
            _skip("tool_calling", "prerequisite_failed")
            return _finalize()
    else:
        _skip("unary_completion")

    # Stage 5: streaming (optional)
    if check_streaming:
        t0 = time.monotonic()
        stream_req = NormalizedRequest(
            model=model_id or provider_model_id,
            messages=[{"role": "user", "content": "Reply with ok."}],
            stream=True,
        )
        quota_spent = True
        try:
            chunks = 0
            async for _chunk in adapter.stream_chat_completion(
                stream_req, provider_model_id, resolved_key
            ):
                chunks += 1
            if chunks == 0:
                stages.append(
                    HealthCheckStage(
                        name="streaming",
                        status="fail",
                        latency_ms=_elapsed_ms(t0),
                        error_category="empty_stream",
                    )
                )
                _skip("tool_calling", "prerequisite_failed")
                return _finalize()
            stages.append(
                HealthCheckStage(
                    name="streaming",
                    status="pass",
                    latency_ms=_elapsed_ms(t0),
                )
            )
        except Exception as exc:
            cat, retry_after = _error_category_and_retry(exc)
            stages.append(
                HealthCheckStage(
                    name="streaming",
                    status="fail",
                    latency_ms=_elapsed_ms(t0),
                    error_category=cat,
                    retry_after_seconds=retry_after,
                )
            )
            _skip("tool_calling", "prerequisite_failed")
            return _finalize()
    else:
        _skip("streaming")

    # Stage 6: tool_calling (optional)
    if check_tools:
        t0 = time.monotonic()
        tool_req = NormalizedRequest(
            model=model_id or provider_model_id,
            messages=[{"role": "user", "content": "Call the ping tool."}],
            stream=False,
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "ping",
                        "description": "Return pong.",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
            tool_choice="auto",
        )
        quota_spent = True
        try:
            await adapter.chat_completion(tool_req, provider_model_id, resolved_key)
            stages.append(
                HealthCheckStage(
                    name="tool_calling",
                    status="pass",
                    latency_ms=_elapsed_ms(t0),
                )
            )
        except Exception as exc:
            cat, retry_after = _error_category_and_retry(exc)
            stages.append(
                HealthCheckStage(
                    name="tool_calling",
                    status="fail",
                    latency_ms=_elapsed_ms(t0),
                    error_category=cat,
                    retry_after_seconds=retry_after,
                )
            )
    else:
        _skip("tool_calling")

    return _finalize()
