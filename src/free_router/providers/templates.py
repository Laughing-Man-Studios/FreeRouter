"""Declarative ``ProviderTemplate`` schema and read-only catalog loader (M7, ADR-0019).

Templates live in ``src/free_router/providers/template_definitions/*.yaml`` (and
optionally in ``ROUTER_TEMPLATES_DIR``) as **read-only discovery inputs**. A
catalog entry alone cannot route traffic and does not appear in
``supported_providers()`` until an operator explicitly registers a snapshot copy
via ``POST /admin/v1/providers``.

Compliance and secret boundaries enforced here:
- No API keys, secrets, or tokens may appear in any template.
- No arbitrary env-var override (ADR-0002 ``<PROVIDER>_KEY_<ALIAS>`` governs).
- No ``key_cap`` override (``_KEY_CAPS`` in ``core/config.py`` governs).
- Extra HTTP headers are restricted to a small non-secret allowlist.
- ``base_url`` must be ``https://`` (``http://`` loopback only via explicit
  test-context opt-in).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from free_router.core.config import Capabilities
from free_router.quota.dimensions import QuotaDimension

__all__ = [
    "ALLOWED_EXTRA_HEADERS",
    "BUILTIN_CUSTOM_PROVIDERS",
    "FORBIDDEN_TEMPLATE_FIELDS",
    "TEMPLATE_DEFINITIONS_DIR",
    "TEMPLATE_NAME_PATTERN",
    "TEMPLATES_DIR_ENV_VAR",
    "AuthScheme",
    "PoolingPolicy",
    "ProviderCompliance",
    "ProviderProtocol",
    "ProviderQuirks",
    "ProviderTemplate",
    "SuggestedModel",
    "TemplateCatalog",
    "TemplateCatalogError",
    "TemplateStatus",
    "load_template_catalog",
    "template_digest",
]

ProviderProtocol = Literal["openai_compatible", "custom"]
AuthScheme = Literal["bearer"]
PoolingPolicy = Literal["unknown", "prohibited", "permitted"]
TemplateStatus = Literal["draft", "validated", "active"]

BUILTIN_CUSTOM_PROVIDERS: frozenset[str] = frozenset({"google", "mistral"})
"""Built-in providers implemented as custom Python ``ProviderAdapter`` subclasses."""

ALLOWED_EXTRA_HEADERS: frozenset[str] = frozenset({"http-referer", "x-title", "user-agent"})
"""Explicit case-insensitive allowlist of non-secret static headers."""

FORBIDDEN_TEMPLATE_FIELDS: frozenset[str] = frozenset(
    {
        "api_key",
        "api_keys",
        "secret",
        "token",
        "key_cap",
        "env_var",
        "env_var_name",
    }
)
"""Field names rejected with explicit ADR-0002 / CONSTITUTION §6.1 guidance."""

TEMPLATE_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_SAFE_HEADER_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9-]*$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

TEMPLATES_DIR_ENV_VAR = "ROUTER_TEMPLATES_DIR"
TEMPLATE_DEFINITIONS_DIR = Path(__file__).resolve().parent / "template_definitions"


class TemplateCatalogError(RuntimeError):
    """Raised when a template catalog file cannot be read or fails validation."""


def _reject_forbidden_keys(data: Any) -> Any:
    if isinstance(data, Mapping):
        for key in data:
            if isinstance(key, str) and key.lower() in FORBIDDEN_TEMPLATE_FIELDS:
                raise ValueError(
                    f"Field '{key}' is forbidden in ProviderTemplate. Secrets and "
                    "env-var names are governed by ADR-0002 (<PROVIDER>_KEY_<ALIAS>), "
                    "and key caps are code-enforced per CONSTITUTION §6.1."
                )
    return data


def _validate_https_url(url: str, *, allow_insecure_loopback: bool = False) -> str:
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("URL must not be empty.")
    if "${" in cleaned:
        raise ValueError("URL must not contain environment-variable placeholders.")
    parsed = urlsplit(cleaned)
    if parsed.username or parsed.password:
        raise ValueError("URL must not embed credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("URL must not include query parameters or fragments.")
    if parsed.scheme == "https":
        if not parsed.hostname:
            raise ValueError(f"URL must include a hostname: {cleaned!r}.")
        return cleaned.rstrip("/")
    if allow_insecure_loopback and parsed.scheme == "http" and parsed.hostname in _LOOPBACK_HOSTS:
        return cleaned.rstrip("/")
    raise ValueError(f"URL must use https:// (got scheme '{parsed.scheme}').")


def _validate_relative_path(path: str, *, field_name: str) -> str:
    cleaned = path.strip()
    if not cleaned.startswith("/"):
        raise ValueError(f"{field_name} must start with '/'.")
    if ".." in cleaned.split("/"):
        raise ValueError(f"{field_name} must not contain '..' path segments.")
    if "://" in cleaned or "?" in cleaned or "#" in cleaned or "${" in cleaned:
        raise ValueError(f"{field_name} must be a plain relative path.")
    return cleaned


class ProviderQuirks(BaseModel):
    """Closed set of documented OpenAI-compatibility quirk flags."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    include_usage_in_stream: Literal["when_requested", "always", "never"] = "when_requested"
    supports_system_role: bool = True
    max_temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    error_envelope_variant: Literal["openai", "message_only"] = "openai"
    retry_after_header: str = "Retry-After"

    @field_validator("retry_after_header")
    @classmethod
    def _validate_retry_after_header(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SAFE_HEADER_NAME_PATTERN.fullmatch(cleaned):
            raise ValueError(f"Invalid HTTP header name '{value}'.")
        return cleaned


class ProviderCompliance(BaseModel):
    """Documented terms-of-service and pacing metadata for a provider template."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tos_url: str | None = None
    tos_reviewed_at: str | None = None
    pooling_policy: PoolingPolicy = "unknown"
    min_request_interval_ms: int = Field(default=0, ge=0)
    notes: str | None = None

    @field_validator("tos_url")
    @classmethod
    def _validate_tos_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_https_url(value, allow_insecure_loopback=False)


class SuggestedModel(BaseModel):
    """Advisory model prefill hint carried by a template (never auto-created)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    display_name: str | None = None
    capabilities: Capabilities | None = None
    quota: list[QuotaDimension] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("SuggestedModel.id must not be empty.")
        return cleaned


class ProviderTemplate(BaseModel):
    """Declarative, secret-free provider onboarding specification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    display_name: str
    protocol: ProviderProtocol
    base_url: str | None = None
    chat_path: str = "/v1/chat/completions"
    models_path: str | None = "/v1/models"
    auth_scheme: AuthScheme = "bearer"
    extra_headers: dict[str, str] = Field(default_factory=dict)
    quirks: ProviderQuirks = Field(default_factory=ProviderQuirks)
    compliance: ProviderCompliance = Field(default_factory=ProviderCompliance)
    default_capabilities: Capabilities | None = None
    default_quota: list[QuotaDimension] = Field(default_factory=list)
    suggested_models: list[SuggestedModel] = Field(default_factory=list)
    status: TemplateStatus = "draft"

    @model_validator(mode="before")
    @classmethod
    def _check_forbidden_fields(cls, data: Any) -> Any:
        return _reject_forbidden_keys(data)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not TEMPLATE_NAME_PATTERN.fullmatch(value):
            raise ValueError(f"Template name '{value}' must match {TEMPLATE_NAME_PATTERN.pattern}.")
        return value

    @field_validator("display_name")
    @classmethod
    def _validate_display_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("display_name must not be empty.")
        return cleaned

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return None
        allow_loopback = bool(
            isinstance(info.context, Mapping) and info.context.get("allow_insecure_loopback", False)
        )
        return _validate_https_url(value, allow_insecure_loopback=allow_loopback)

    @field_validator("chat_path")
    @classmethod
    def _validate_chat_path(cls, value: str) -> str:
        return _validate_relative_path(value, field_name="chat_path")

    @field_validator("models_path")
    @classmethod
    def _validate_models_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_relative_path(value, field_name="models_path")

    @field_validator("extra_headers")
    @classmethod
    def _validate_extra_headers(cls, value: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for header_name, header_val in value.items():
            if not _SAFE_HEADER_NAME_PATTERN.fullmatch(header_name):
                raise ValueError(f"Invalid HTTP header name '{header_name}'.")
            if header_name.lower() not in ALLOWED_EXTRA_HEADERS:
                raise ValueError(
                    f"Header '{header_name}' is not in the safe extra_headers allowlist "
                    f"({', '.join(sorted(ALLOWED_EXTRA_HEADERS))})."
                )
            if "\r" in header_val or "\n" in header_val:
                raise ValueError(f"Header '{header_name}' value must not contain CR/LF.")
            if "${" in header_val:
                raise ValueError(
                    f"Header '{header_name}' must not contain environment-variable placeholders."
                )
            cleaned[header_name] = header_val
        return cleaned

    @model_validator(mode="after")
    def _validate_protocol_and_models(self) -> ProviderTemplate:
        if self.protocol == "openai_compatible":
            if not self.base_url:
                raise ValueError("base_url is required when protocol='openai_compatible'.")
            if self.name in BUILTIN_CUSTOM_PROVIDERS:
                raise ValueError(
                    f"openai_compatible template '{self.name}' cannot shadow built-in "
                    "custom adapter."
                )
        elif self.protocol == "custom":
            if self.name not in BUILTIN_CUSTOM_PROVIDERS:
                raise ValueError(
                    f"custom template '{self.name}' must name an existing custom adapter "
                    f"({', '.join(sorted(BUILTIN_CUSTOM_PROVIDERS))})."
                )

        seen_ids: set[str] = set()
        for model in self.suggested_models:
            if model.id in seen_ids:
                raise ValueError(
                    f"Duplicate suggested_models id '{model.id}' in template '{self.name}'."
                )
            seen_ids.add(model.id)
        return self


def template_digest(template: ProviderTemplate) -> str:
    """Return a canonical SHA-256 hex digest of a validated template snapshot."""
    canonical = json.dumps(
        template.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True, slots=True)
class TemplateCatalog:
    """Read-only collection of discovered provider templates."""

    templates: Mapping[str, ProviderTemplate] = field(default_factory=dict)

    def get(self, name: str) -> ProviderTemplate | None:
        return self.templates.get(name)

    def list_sorted(self) -> list[ProviderTemplate]:
        return [self.templates[name] for name in sorted(self.templates)]


def _load_yaml_dir(
    directory: Path,
    *,
    allow_insecure_loopback: bool = False,
) -> dict[str, ProviderTemplate]:
    loaded: dict[str, ProviderTemplate] = {}
    if not directory.is_dir():
        return loaded
    files = sorted(
        p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in (".yaml", ".yml")
    )
    for path in files:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise TemplateCatalogError(f"Failed to read template '{path}': {exc}") from exc
        if not isinstance(raw, dict):
            raise TemplateCatalogError(f"Template '{path}' must be a YAML mapping.")
        try:
            tpl = ProviderTemplate.model_validate(
                raw,
                context={"allow_insecure_loopback": allow_insecure_loopback},
            )
        except Exception as exc:
            raise TemplateCatalogError(f"Invalid template '{path}': {exc}") from exc
        if tpl.name in loaded:
            raise TemplateCatalogError(f"Duplicate template name '{tpl.name}' in '{path}'.")
        loaded[tpl.name] = tpl
    return loaded


def load_template_catalog(
    *,
    builtin_dir: Path | None = None,
    extra_dir: Path | None = None,
    allow_insecure_loopback: bool = False,
) -> TemplateCatalog:
    """Load packaged templates plus optional ``ROUTER_TEMPLATES_DIR`` catalog entries."""
    base_dir = TEMPLATE_DEFINITIONS_DIR if builtin_dir is None else builtin_dir
    templates = _load_yaml_dir(base_dir, allow_insecure_loopback=allow_insecure_loopback)

    env_dir = os.environ.get(TEMPLATES_DIR_ENV_VAR)
    resolved_extra = extra_dir if extra_dir is not None else (Path(env_dir) if env_dir else None)
    if resolved_extra is not None:
        extras = _load_yaml_dir(resolved_extra, allow_insecure_loopback=allow_insecure_loopback)
        for name, tpl in extras.items():
            if name in templates:
                raise TemplateCatalogError(
                    f"Template '{name}' in '{resolved_extra}' collides with a packaged template."
                )
            templates[name] = tpl
    return TemplateCatalog(templates=templates)
