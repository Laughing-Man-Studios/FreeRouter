"""Configuration loading and startup validation.

Configuration sources, highest precedence first:

1. Explicit initialisation values (used by tests).
2. Process environment variables.
3. An uncommitted local ``.env`` file.
4. ``config.yaml``.

Environment variables therefore strictly override ``config.yaml`` values, as
required by ADR-001. Secrets are read from the environment only: the YAML
source rejects both ``${VAR}`` references and secret-named fields, so a key
can never end up in version-controlled configuration (spec 6, CONSTITUTION 9.2).
"""

from __future__ import annotations

import contextvars
import logging
import os
import re
import unicodedata
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import dotenv_values
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    SerializerFunctionWrapHandler,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from free_router.quota.dimensions import Provenance, QuotaDimension

KEY_ALIAS_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
"""Aliases become environment-variable suffixes, so they are restricted.

The alias is the only key identifier permitted in a log line or the database
(CONSTITUTION §9.1). Restricting it to an identifier-shaped string means an
alias cannot smuggle a newline, a quote, or a path separator into a log record.
"""

CLIENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
"""Bounded ASCII identifier pattern for ``X-Router-Client-Id`` and ``disabled_clients``.

Matched with :meth:`re.Pattern.fullmatch` without stripping so leading/trailing
whitespace and trailing newlines are rejected (fail-closed, spec §6).
"""


def is_valid_client_id(value: str) -> bool:
    """Return True if ``value`` is a valid bounded advisory client identifier."""
    return CLIENT_ID_PATTERN.fullmatch(value) is not None


DEFAULT_KEY_ALIASES = ("primary",)
"""The alias used when a model does not declare any.

One key is the normal case and must cost nothing to express, so a
single-key deployment writes no ``key_aliases`` at all.
"""

_KEY_CAP_DEFAULT = 2
"""Cap applied to a provider with no recorded compliance classification.

Fail-safe. CONSTITUTION §6.1 permits uncapped pooling only where a provider's
terms *explicitly* permit it, so a provider nobody has evaluated gets the
conservative limit rather than the benefit of the doubt.
"""

_KEY_CAPS: Mapping[str, int | None] = {
    "google": 2,
    "mistral": None,
}
"""Per-provider key caps, from the Issue #51 compliance evaluation (ADR-0003 §3).

**This is code rather than configuration deliberately.** CONSTITUTION §2 makes
configuration the source of non-secret *policy*, but this limit is a compliance
constraint. Exposing it in ``config.yaml`` would mean anyone who can edit the
file can raise a constitutional limit, which defeats the point of having one.
What legitimately changes is the *classification* of a provider when its terms
change, and that is a reviewed code change recorded in an ADR.

Google is capped at 2 because its quota is per project, so a second key shares
the first one's bucket and pooling conveys no capacity. Mistral permits multiple
keys per organization as a first-class capability with no prohibition in its
terms, so CONSTITUTION §6.1's cap does not apply to it.
"""


def key_cap_for(provider: str) -> int | None:
    """The key cap for a provider, or ``None`` when pooling is permitted.

    An unrecognised provider returns :data:`_KEY_CAP_DEFAULT` rather than
    ``None``. Mistral's ``None`` is a recorded compliance conclusion; an unknown
    provider's would not be, and the two must not be conflated.
    """
    return _KEY_CAPS.get(provider, _KEY_CAP_DEFAULT)


def key_env_var(provider: str, alias: str) -> str:
    """The environment variable holding the key material for an alias.

    **Derived from the provider and alias, never taken from configuration.**
    Accepting a variable name from ``config.yaml`` would let the file direct the
    router at any environment variable on the host, which is exactly the
    capability ADR-0002 exists to withhold.
    """
    return f"{provider.upper()}_KEY_{alias.upper()}"


SUPPORTED_ADVISORY_PROVIDERS: frozenset[str] = frozenset({"google"})
"""Decision-model providers supported by the isolated advisory utility resource."""

QUESTION_SET_V1_CANONICAL: Mapping[str, frozenset[str]] = {
    "task_type": frozenset(
        {"coding", "agentic_tool_use", "chat_summarization", "extraction", "other"}
    ),
    "difficulty": frozenset({"1", "2", "3", "4", "5"}),
    "deep_reasoning_needed": frozenset({"no", "yes"}),
}
"""Canonical v1 question identifiers and option vocabularies (spec §4)."""


def advisory_key_env_var(provider: str, alias: str) -> str:
    """The dedicated environment variable holding advisory key material.

    **Derived from provider and alias, never taken from configuration.**
    Distinct from :func:`key_env_var` so advisory credentials can never collide
    with or fall back to chat provider keys (ADR-0017).
    """
    return f"ROUTER_ADVISORY_{provider.upper()}_KEY_{alias.upper()}"


def validate_key_aliases(value: list[str]) -> list[str]:
    """Require aliases to be well-formed, present, and unique.

    Shared by :class:`ModelConfig` and :class:`AdvisoryConfig`.
    """
    if not value:
        raise ValueError(
            "key_aliases must not be empty. Omit the field entirely for the "
            f"default single key ('{DEFAULT_KEY_ALIASES[0]}')."
        )
    seen: set[str] = set()
    for alias in value:
        if not KEY_ALIAS_PATTERN.match(alias):
            raise ValueError(
                f"key alias '{alias}' must start with a letter and contain only "
                "letters, digits and underscores. Aliases become environment "
                "variable suffixes and appear in log lines, so an alias shaped "
                "like anything else is refused."
            )
        lowered = alias.lower()
        if lowered in seen:
            raise ValueError(
                f"duplicate key alias '{alias}'. Aliases must be unique within a "
                "model, since the alias is the only key identifier in a log."
            )
        seen.add(lowered)
    return value


DEFAULT_CONFIG_FILENAME = "config.yaml"
"""Filename looked up in the current working directory when no path is given."""

CONFIG_PATH_ENV_VAR = "ROUTER_CONFIG_PATH"
"""Environment variable naming an explicit ``config.yaml`` location."""

DOTENV_FILENAME = ".env"
"""Uncommitted local secrets file, matching ``SettingsConfigDict(env_file=...)``."""

_FORBIDDEN_YAML_KEYS = frozenset(
    {
        "api_key",
        "api_keys",
        "gemini_api_key",
        "keys",
        "password",
        "secret",
        "token",
    }
)
"""Field names that must never appear in ``config.yaml``. Keys are env-only."""

_PLACEHOLDER = "${"
"""Prefix of an environment variable reference such as ``${GEMINI_API_KEY}``."""

_config_path_override: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "free_router_config_path", default=None
)
"""Carries an explicit path from :func:`load_config` into the YAML settings source.

``BaseSettings.__init__`` offers no per-call hook for passing a file path to a
custom source, so the path travels via a context variable. Configuration is
loaded once during startup, before the server accepts traffic.
"""

logger = logging.getLogger(__name__)


class ConfigError(RuntimeError):
    """A condition that must prevent the process from starting."""


CapabilityProvenance = Literal["published", "measured", "assumed"]


class CapabilityValue[T](BaseModel):
    """A capability declaration with auditable provenance (ADR-0008).

    T is generic (int, bool) so that capability types remain strict under
    ``mypy --strict`` without unions or casts.
    """

    model_config = ConfigDict(extra="forbid", strict=True)
    """Strict on purpose: ``value: true`` must not become a 1-token context
    window, and ``value: "yes"`` must not become a verified capability. The
    schema is closed, so a value of the wrong YAML type is a configuration
    error rather than something to coerce.
    """

    value: T
    provenance: CapabilityProvenance
    source: str | None = None

    @property
    def is_usable(self) -> bool:
        """Whether this capability is verified and eligible to satisfy requirements.

        Assumed capabilities are recorded for documentation only and treated as
        unknown by requirement filters (spec §1, ADR-0008).
        """
        return self.provenance in ("published", "measured")

    @model_validator(mode="after")
    def _validate_source(self) -> CapabilityValue[T]:
        if self.provenance in ("published", "measured"):
            if not self.source or not self.source.strip():
                raise ValueError(
                    f"source is required when provenance is '{self.provenance}'. "
                    "Name the document and date, or the measurement (spec Requirement 1, ADR-0008)."
                )
        elif self.provenance == "assumed":
            if self.source is not None:
                raise ValueError(
                    "source must not be provided when provenance is 'assumed'. "
                    "Assumed capabilities are unverified; recording a source would claim "
                    "verification that does not exist (spec Requirement 1, ADR-0008)."
                )
        return self


class RoutingWeights(BaseModel):
    """Routing weights for auto-selection (spec §2, ADR-0010).

    Weights are non-negative relative numbers. They are normalized by dividing by
    their total sum, so they may be fractions, percentages or points.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    quality: float = Field(default=0.60, ge=0, allow_inf_nan=False)
    tool_support: float = Field(default=0.30, ge=0, allow_inf_nan=False)
    latency: float = Field(default=0.10, ge=0, allow_inf_nan=False)
    cost: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def _validate_weight_keys(cls, data: Any) -> Any:
        if isinstance(data, dict):
            allowed = {"quality", "tool_support", "latency", "cost"}
            for key in sorted(data.keys()):
                if key in ("quota", "reliability"):
                    raise ValueError(
                        f"weight '{key}' is not supported: {key} is a hard constraint "
                        "(quota/health), not a score dimension (spec §2, ADR-0010)."
                    )
                if key not in allowed:
                    raise ValueError(
                        f"unknown weight key '{key}'. Supported weights are: "
                        "quality, tool_support, latency, cost."
                    )
        return data

    @model_validator(mode="after")
    def _validate_total_weight(self) -> RoutingWeights:
        baseline_total = self.quality + self.tool_support + self.latency
        if baseline_total <= 0:
            raise ValueError(
                f"total weight must be greater than zero (baseline quality + tool_support + "
                f"latency), found {baseline_total}. At least one baseline weight dimension must "
                "be positive (spec §2, §9)."
            )
        return self

    @model_serializer(mode="wrap")
    def _omit_unset_cost(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if data.get("cost") is None:
            data.pop("cost", None)
        return data


class RoutingConfig(BaseModel):
    """Router-controlled virtual model policy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    weights: RoutingWeights
    latency_ceiling_ms: int = Field(default=5000, gt=0)


class RoutingPrior(BaseModel):
    """Operator-declared priors. Not measurements; see spec R2, ADR-0010."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    quality: int = Field(ge=0, le=100)
    latency_ms: int = Field(gt=0)
    cost: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_serializer(mode="wrap")
    def _omit_unset_cost(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if data.get("cost") is None:
            data.pop("cost", None)
        return data


class Capabilities(BaseModel):
    """The capability set declared by a model (spec §1, ROADMAP §3.7)."""

    model_config = ConfigDict(extra="forbid")

    context_window: CapabilityValue[int]
    supports_streaming: CapabilityValue[bool]
    supports_tools: CapabilityValue[bool]
    supports_vision: CapabilityValue[bool]
    supports_json_schema: CapabilityValue[bool]

    @field_validator("context_window")
    @classmethod
    def _validate_context_window(cls, value: CapabilityValue[int]) -> CapabilityValue[int]:
        if value.value <= 0:
            raise ValueError(
                f"context_window must be a positive integer, found {value.value}. "
                "Zero or negative is not a small context window, it is a missing "
                "one wearing a number."
            )
        return value


class ModelConfig(BaseModel):
    """A single externally-addressable model and its provider mapping."""

    model_config = ConfigDict(extra="forbid")

    id: str
    provider: str
    provider_id: str
    capabilities: Capabilities
    routing: RoutingPrior | None = None
    fallback_models: list[str] = Field(default_factory=list)
    cooldown_seconds: float = Field(default=60.0, gt=0)
    """How long to wait after a rate limit before this model may be dispatched again.

    Per provider/model rather than global (spec "Configuration is the source of
    non-secret policy"): a provider whose window rolls over in a minute and one
    whose daily budget resets at midnight Pacific must not share a value.

    This is a **floor**. A provider that states its own retry delay wins when it
    asks for longer, never when it asks for less -- CONSTITUTION §6.1 forbids
    retrying into a rate limit, and shortening the wait is precisely that.
    """
    quota: list[QuotaDimension] = Field(default_factory=list)
    """Level 1 quota limits for this model.

    Deliberately keyed on ``(provider, provider_id)`` rather than on a key
    alias: Google's limits apply per *project*, so two keys in one project share
    one bucket and a per-key counter would report headroom that does not exist.
    See :mod:`free_router.quota.dimensions`.

    Empty means no dimensions are enforced. An unverified limit is omitted
    rather than declared infinite, because an omitted dimension is a visible gap
    while an infinite one would be a false guarantee.
    """
    key_aliases: list[str] = Field(default_factory=lambda: list(DEFAULT_KEY_ALIASES))
    """Named slots for this model's key material. Names slots, never secrets.

    Key material lives in the environment under the variable
    :func:`key_env_var` derives from the provider and alias. The alias is the
    only key identifier permitted in logs or the database (CONSTITUTION §9.1).

    This is a *permitted structural field*, deliberately distinct from the
    secret-named fields in :data:`_FORBIDDEN_YAML_KEYS`. ``key_aliases`` cannot
    carry a secret because it names nothing but the slot the secret occupies.
    """

    @field_validator("key_aliases")
    @classmethod
    def _validate_aliases(cls, value: list[str]) -> list[str]:
        """Require aliases to be well-formed, present, and unique.

        Raises:
            ValueError: On an empty list, a duplicate, or a malformed alias.
        """
        return validate_key_aliases(value)

    @model_validator(mode="after")
    def _validate_cap(self) -> ModelConfig:
        """Enforce the per-provider key cap as a validation failure.

        CONSTITUTION §6.1's limit exists to reduce account-suspension risk. A
        limit honoured by convention fails exactly when it is under pressure, so
        exceeding it stops startup.

        Raises:
            ValueError: If the model declares more aliases than its provider's cap.
        """
        cap = key_cap_for(self.provider)
        if cap is not None and len(self.key_aliases) > cap:
            raise ValueError(
                f"model '{self.id}' declares {len(self.key_aliases)} key aliases but "
                f"provider '{self.provider}' permits at most {cap}. Pooling is capped "
                "under CONSTITUTION 6.1 Conservative Compliance Mode; see ADR-0003."
            )
        return self

    @field_validator("fallback_models")
    @classmethod
    def _validate_fallback_duplicates(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        for item in value:
            if item in seen:
                raise ValueError(
                    f"duplicate fallback_models entry '{item}'. Fallbacks must be unique."
                )
            seen.add(item)
        return value

    @model_validator(mode="after")
    def _validate_fallback_self_reference(self) -> ModelConfig:
        if self.id in self.fallback_models:
            raise ValueError(
                f"model '{self.id}' declares self-referential fallback_models entry "
                f"'{self.id}'. A model cannot fall back to itself (spec §7)."
            )
        return self


class TelemetryConfig(BaseModel):
    """Operational telemetry and EWMA estimator settings (M5, spec §10)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    half_life_seconds: float = Field(default=3600.0, gt=0, allow_inf_nan=False)
    min_samples: int = Field(default=5, ge=1)
    reliability_floor: float = Field(default=0.5, ge=0.0, le=1.0, allow_inf_nan=False)
    retention_days: int = Field(default=30, ge=1)
    max_observations: int = Field(default=10_000, ge=1)


def validate_question_options(options: list[str] | tuple[str, ...]) -> list[str]:
    """Validate choice option keys against the Decisions API contract (T136).

    Requires 2–255 unique non-empty strings up to 128 characters, with no
    leading/trailing whitespace, control characters, or non-ASCII spaces.
    """
    if len(options) < 2 or len(options) > 255:
        raise ValueError(f"choice question must declare 2 to 255 options, found {len(options)}.")
    seen: set[str] = set()
    validated: list[str] = []
    for option in options:
        if not isinstance(option, str) or not option:
            raise ValueError("question options must be non-empty strings.")
        if len(option) > 128:
            raise ValueError(f"question option '{option[:16]}...' exceeds 128 characters.")
        if option != option.strip():
            raise ValueError(f"question option '{option}' must not have leading/trailing spaces.")
        for ch in option:
            if unicodedata.category(ch).startswith("C"):
                raise ValueError(f"question option '{option}' must not contain control characters.")
            if ch.isspace() and ch != " ":
                raise ValueError(f"question option '{option}' must not contain non-ASCII spaces.")
        if option in seen:
            raise ValueError(f"duplicate question option '{option}'.")
        seen.add(option)
        validated.append(option)
    return validated


class QuestionDefinition(BaseModel):
    """One closed-set question sent to the advisory decision model (spec §4)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64)
    prompt: str = Field(min_length=1, max_length=512)
    options: list[str] = Field(min_length=2, max_length=255)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not KEY_ALIAS_PATTERN.match(value):
            raise ValueError(
                f"question id '{value}' must start with a letter and contain only "
                "letters, digits and underscores."
            )
        return value

    @field_validator("prompt")
    @classmethod
    def _validate_prompt(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("question prompt must not be empty or whitespace.")
        return stripped

    @field_validator("options")
    @classmethod
    def _validate_options(cls, value: list[str]) -> list[str]:
        return validate_question_options(value)


class QuestionSet(BaseModel):
    """Versioned set of questions evaluated in one advisory call (spec §4)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = Field(min_length=1, max_length=64)
    questions: list[QuestionDefinition] = Field(min_length=1, max_length=1000)

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("question_set.version must not be empty or whitespace.")
        return stripped

    @model_validator(mode="after")
    def _validate_questions(self) -> QuestionSet:
        seen_ids: set[str] = set()
        by_id: dict[str, QuestionDefinition] = {}
        for question in self.questions:
            if question.id in seen_ids:
                raise ValueError(f"duplicate question id '{question.id}' in question_set.")
            seen_ids.add(question.id)
            by_id[question.id] = question

        if self.version == "v1":
            for canonical_id, canonical_options in QUESTION_SET_V1_CANONICAL.items():
                q = by_id.get(canonical_id)
                if q is None:
                    raise ValueError(
                        f"question_set v1 requires canonical question '{canonical_id}'."
                    )
                actual_options = set(q.options)
                if actual_options != canonical_options:
                    raise ValueError(
                        f"question_set v1 question '{canonical_id}' must declare options "
                        f"{sorted(canonical_options)}, found {sorted(actual_options)}."
                    )
        return self


def _reject_placeholder_quota(dimensions: list[QuotaDimension], field_name: str) -> None:
    if not dimensions:
        raise ValueError(f"advisory.{field_name} must not be empty.")
    for dim in dimensions:
        if dim.provenance is Provenance.PLACEHOLDER:
            raise ValueError(
                f"advisory.{field_name} must use 'published' or 'measured' provenance; "
                "'placeholder' limits are rejected for the advisory resource (spec §3, ADR-0017)."
            )


class AdvisoryConfig(BaseModel):
    """Optional decision-model advisory routing stage configuration (M8, spec §3)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    model: str
    fallback_model: str | None = None
    key_aliases: list[str] = Field(default_factory=lambda: list(DEFAULT_KEY_ALIASES))
    mode: Literal["shadow", "active"] = "shadow"
    selection_policy: Literal["cheapest_adequate", "quality_first"] = "cheapest_adequate"
    quota: list[QuotaDimension] = Field(min_length=1)
    fallback_quota: list[QuotaDimension] | None = None
    question_set: QuestionSet
    max_input_chars: int = Field(default=2000, gt=0)
    max_system_chars: int = Field(default=400, ge=0)
    cache_ttl_seconds: float = Field(default=300.0, gt=0, allow_inf_nan=False)
    cache_max_entries: int = Field(default=512, ge=1)
    timeout_seconds: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    max_weight_adjustment: float = Field(default=0.2, ge=0.0, le=0.5, allow_inf_nan=False)
    near_tie_margin: float = Field(default=0.02, ge=0.0, le=1.0, allow_inf_nan=False)
    breaker_failure_threshold: int = Field(default=3, ge=1)
    breaker_cooldown_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    disabled_clients: list[str] = Field(default_factory=list)

    @field_validator("provider")
    @classmethod
    def _validate_provider(cls, value: str) -> str:
        if value not in SUPPORTED_ADVISORY_PROVIDERS:
            supported = ", ".join(sorted(SUPPORTED_ADVISORY_PROVIDERS))
            raise ValueError(
                f"unsupported advisory provider '{value}'. Supported providers: {supported}."
            )
        return value

    @field_validator("model")
    @classmethod
    def _validate_model(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("advisory.model must not be empty.")
        return stripped

    @field_validator("fallback_model")
    @classmethod
    def _validate_fallback_model(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("advisory.fallback_model must not be empty.")
        return stripped

    @field_validator("key_aliases")
    @classmethod
    def _validate_advisory_aliases(cls, value: list[str]) -> list[str]:
        return validate_key_aliases(value)

    @field_validator("disabled_clients")
    @classmethod
    def _validate_disabled_clients(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        for client_id in value:
            if not is_valid_client_id(client_id):
                raise ValueError(
                    "advisory.disabled_clients entries must match "
                    "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ (no spaces, slashes, quotes, "
                    "non-ASCII, or control characters)."
                )
            if client_id in seen:
                raise ValueError(f"duplicate advisory.disabled_clients entry '{client_id}'.")
            seen.add(client_id)
        return value

    @model_validator(mode="after")
    def _validate_advisory_invariants(self) -> AdvisoryConfig:
        cap = key_cap_for(self.provider)
        if cap is not None and len(self.key_aliases) > cap:
            raise ValueError(
                f"advisory declares {len(self.key_aliases)} key aliases but provider "
                f"'{self.provider}' permits at most {cap} (CONSTITUTION §6.1)."
            )

        _reject_placeholder_quota(self.quota, "quota")

        has_model = self.fallback_model is not None
        has_quota = self.fallback_quota is not None
        if has_model != has_quota:
            raise ValueError(
                "advisory.fallback_model and advisory.fallback_quota must be configured together; "
                "setting only one is invalid (spec §3)."
            )
        if self.fallback_model is not None and self.fallback_model == self.model:
            raise ValueError(
                f"advisory.fallback_model ('{self.fallback_model}') must differ from "
                f"advisory.model ('{self.model}')."
            )
        if self.fallback_quota is not None:
            _reject_placeholder_quota(self.fallback_quota, "fallback_quota")

        if self.max_system_chars > self.max_input_chars:
            raise ValueError(
                f"advisory.max_system_chars ({self.max_system_chars}) must not exceed "
                f"advisory.max_input_chars ({self.max_input_chars})."
            )
        return self


class QuotaConfig(BaseModel):
    """Router-wide quota behaviour shared by every provider."""

    model_config = ConfigDict(extra="forbid")

    estimation_safety_margin: float = Field(default=1.1, gt=1.0)
    """Multiplier applied to estimated tokens before reserving (CONSTITUTION §8.2).

    Must exceed 1.0. An estimate below the true figure reserves less capacity
    than the request will consume, which is precisely the overshoot the
    reservation cycle exists to prevent.
    """

    output_token_assumption: int = Field(default=1025, ge=0)
    """Tokens assumed for a response that has not been generated yet (B1).

    The reservation must cover the response as well as the request, because
    under-reserving output is what breaches a token-per-minute ceiling. The
    output size is unknowable before dispatch, so it is an **assumption** -- and
    an assumption hidden inside a constant is a policy nobody can see or change.

    **Global rather than per-model.** It is a policy number, not a measured one;
    the measured part, the input estimate, is already per-model in effect
    because it is computed from the request. A per-model value would invite the
    belief that it is calibrated, and a value that is not calibrated is worse
    than one that obviously is not.

    1025 is about 6x the measured output of a short-paragraph response -- 146
    tokens on Gemini, 178 on Mistral -- and roughly 8% of Gemini's 250K TPM
    ceiling at the 15 RPM burst limit. It is refunded on reconciliation, so
    over-reserving costs a transient reservation rather than capacity.
    """


class DispatchConfig(BaseModel):
    """Retry budget and failure policy for the dispatch loop.

    Defaults are deliberately small. **Every retry consumes real quota**: the
    request was sent, so it counts against the provider's per-minute and
    per-day ceilings even though it produced nothing. Against measured limits of
    15 RPM and 500 RPD for ``gemini-3.5-flash-lite``, an aggressive retry policy
    spends the day's budget on retries rather than on answers.
    """

    model_config = ConfigDict(extra="forbid")

    max_attempts: int = Field(default=2, ge=1, le=10)
    """Total dispatches permitted for one request, including the first.

    Two means one retry. Bounded because CONSTITUTION §6.1's Conservative
    Compliance Mode exists to stop traffic looking automated; an unbounded retry
    against a failing provider is precisely that pattern.
    """

    attempt_budget_seconds: float = Field(default=15.0, gt=0)
    """How long the dispatcher keeps *starting* new attempts, in seconds.

    A second bound alongside the attempt count, because the two fail differently:
    an attempt count alone lets a few very slow attempts run long past any
    sensible client deadline.

    It gates **starting** an attempt, not an attempt already in flight. That
    distinction became load-bearing on 2026-10-30, when the unary path stopped
    being capped by the 5 s streaming window: a unary generation may now run for
    as long as the read timeout allows, and this budget decides only whether
    there is time left to try again after it fails. Reading it as a hard ceiling
    on total latency would be wrong, and would reintroduce the cap that was just
    removed.

    Fifteen seconds, not ten, because it has to leave room for a retry **behind
    the streaming handshake window** (10 s): the budget is checked before an
    attempt starts, so a budget smaller than the window means the second attempt
    never begins and ``max_attempts`` silently becomes 1. The relationship is
    enforced by ``_check_budget_covers_a_retry`` below, which exists because this
    is exactly the kind of arithmetic that gets retuned in one place and not the
    other.
    """

    backoff_seconds: float = Field(default=0.2, ge=0)
    """Delay before retrying a *transient fault*.

    Applied only to retryable faults -- a 5xx or a timeout. **Never applied to a
    rate limit**: retrying into one is prohibited outright rather than spaced,
    and the cooldown duration governs when capacity returns. The delay here is a
    courtesy to an upstream that may be recovering, not a compliance mechanism.
    """

    @model_validator(mode="after")
    def _check_budget_covers_a_retry(self) -> DispatchConfig:
        """Refuse a budget too small to let the second attempt start.

        The dispatcher checks the budget *before* each attempt, so an attempt
        already running is never truncated. That makes one comparison load
        bearing: if ``attempt_budget_seconds`` is less than the provider handshake
        window plus this backoff, the first attempt consumes the budget and the
        retry the policy promises can never happen. Nothing else in the system
        would report that -- the request simply fails a little sooner, and
        ``max_attempts`` quietly means nothing.

        The window is imported inside the method for two reasons: it is resolved
        from the environment (``ROUTER_PROVIDER_TIMEOUT``) at import time, and
        reading it here gets the value actually in force rather than a copy bound
        when this module was first imported. It also keeps ``core`` from taking a
        module-level dependency on ``providers`` for one number.

        Raises:
            ValueError: If the budget cannot cover the window plus one backoff.
        """
        from free_router.providers.timeout import PROVIDER_TIMEOUT_SECONDS

        minimum = PROVIDER_TIMEOUT_SECONDS + self.backoff_seconds
        if self.attempt_budget_seconds < minimum:
            raise ValueError(
                f"attempt_budget_seconds ({self.attempt_budget_seconds}) must be at "
                f"least the provider window ({PROVIDER_TIMEOUT_SECONDS}) plus the "
                f"retry backoff ({self.backoff_seconds}), or the second attempt can "
                "never start and max_attempts is silently ignored."
            )
        return self


class Config(BaseSettings):
    """Validated application configuration."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # Unrelated keys must not break startup: a developer's .env routinely
        # holds variables this service does not read. Unknown keys in
        # config.yaml are rejected by YamlConfigSource instead, with a message
        # that names the offending key.
        extra="ignore",
    )

    models: list[ModelConfig] = Field(min_length=1)
    routing: RoutingConfig | None = None
    quota: QuotaConfig = Field(default_factory=QuotaConfig)
    dispatch: DispatchConfig = Field(default_factory=DispatchConfig)
    max_cooldown_seconds: float = Field(default=86_400.0, gt=0)
    """Upper bound on a single cooldown, in seconds (clarification B4).

    Twenty-four hours accommodates the longest *legitimate* provider hint -- a
    daily cap resetting at midnight -- while still bounding a lockout caused by
    a clock that jumped backwards. A backwards jump is better detected than
    patched: a restored cooldown is compared against the system clock, and this
    is the backstop for the case that check cannot cover.
    """
    quota_flush_interval_seconds: float = Field(default=20.0, gt=0)
    """Seconds between counter flushes (clarification B2).

    A crash loses up to one interval of counters. Cooldowns are unaffected --
    they are written through the moment they are set.
    """
    provider_read_timeout_seconds: float = Field(default=120.0, gt=0)
    """How long one provider's response **body** may take to arrive, in seconds.

    This is a different phase from the provider window. That window
    (``ROUTER_PROVIDER_TIMEOUT``, 5 s) bounds connection and response headers,
    which were measured at p50 743 ms and p90 2332 ms. This bound spans
    *generation*, which is unbounded in principle, and the two must not be
    conflated.

    120 s is derived from the workload rather than picked for comfort. The router
    reserves against an output assumption of 1025 tokens (B1); at the throughput
    a loaded free tier actually delivers -- roughly 15-30 tokens/second -- a full
    response takes 34-68 s. A bound below that refuses work the provider was
    willing to do. Measured against ``gemini-3.5-flash-lite`` on 2026-10-26,
    generation took 14.7 s, 26.1 s, 49.7 s and 66.7 s; the 66.7 s case was a
    success once the bound allowed it.

    The previous value was 10 s, inherited as an httpx client default and never
    measured for this phase, and it failed **every** request once the provider
    was slow -- with no way to adjust it short of editing the source. It is
    configuration because the right value is a property of the workload and the
    upstream, not of the router.

    Streaming (Batch 5) supersedes this: an incremental read needs a per-chunk
    bound, not a per-response one.
    """
    telemetry: TelemetryConfig | None = None
    """Operational telemetry settings (M5, spec §10).

    Presence enables collection; omission means exact M4 behaviour.
    """
    advisory: AdvisoryConfig | None = None
    """Optional decision-model advisory routing stage (M8, spec §3).

    Presence enables the stage; omission keeps routing and credentials unchanged.
    """
    owned_by: str = "free-router"
    """The deployment owner reported by ``GET /v1/models`` (clarification B5).

    The identity the router is operating as, not the provider. The provider is
    already carried by the model id (``google/...``, ``mistral/...``), so
    repeating it there would add no information.

    No routing decision depends on it, so it is policy rather than a gate -- but
    it is the *operator's* identity rather than the code's, which is why it is
    configuration.
    """
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    audit_retention_days: int = Field(
        default=90,
        ge=1,
        validation_alias=AliasChoices("audit_retention_days", "ROUTER_AUDIT_RETENTION_DAYS"),
    )
    """Retention window for append-only Admin audit records, in days."""

    def model_by_id(self, model_id: str) -> ModelConfig | None:
        """Look up a model configuration by its external identifier.

        Decision C3: lookups are provided directly on Config rather than introducing
        a separate ModelRegistry wrapper class (CONSTITUTION §2.3).
        """
        for model in self.models:
            if model.id == model_id:
                return model
        return None

    @model_validator(mode="after")
    def _validate_unique_model_ids(self) -> Config:
        """Refuse duplicate external ids.

        Ids became load-bearing in M3: ``model_by_id`` and fallback resolution both
        look a model up by id. Two models sharing an id would make the two lookups
        pick different entries (``model_by_id`` returns the first, a dict
        comprehension keeps the last), so the same question would have two answers.
        """
        seen: set[str] = set()
        for model in self.models:
            if model.id in seen:
                raise ValueError(
                    f"duplicate model id '{model.id}'. Model ids are the routing key "
                    "for explicit requests and fallbacks, so they must be unique "
                    "(spec §5, §7)."
                )
            seen.add(model.id)
        return self

    @model_validator(mode="after")
    def _validate_fallback_relationships(self) -> Config:
        models_by_id = {model.id: model for model in self.models}
        for model in self.models:
            for fallback_id in model.fallback_models:
                if fallback_id not in models_by_id:
                    raise ValueError(
                        f"model '{model.id}' declares unknown fallback_models entry "
                        f"'{fallback_id}'. All fallback models must be declared in "
                        "configuration (spec §7)."
                    )
                fallback = models_by_id[fallback_id]
                if fallback.fallback_models:
                    raise ValueError(
                        f"model '{model.id}' declares fallback '{fallback_id}' which itself "
                        f"declares fallback_models ({fallback.fallback_models}). Fallback "
                        "chains are refused: substitution is strictly single-hop "
                        "(spec §5 rule 4, §7, ADR-0009)."
                    )
        return self

    def key_slots(self) -> dict[tuple[str, str], list[str]]:
        """Declared aliases for every model, keyed by ``(provider, provider_id)``.

        Keyed on the provider-native model id rather than the external one,
        because that is what the dispatch path resolves to.
        """
        return {
            (entry.provider, entry.provider_id): list(entry.key_aliases) for entry in self.models
        }

    def resolve_key_material(
        self,
        *,
        managed_pairs: Collection[tuple[str, str]] | None = None,
    ) -> dict[tuple[str, str], dict[str, SecretStr]]:
        """Resolve every declared alias to its key material from the environment.

        Called at startup so a missing credential aborts the process rather than
        surfacing as a 401 on the first request.

        **Precedence matches the rest of the configuration** (ADR-001): process
        environment first, then an uncommitted ``.env``. ``.env`` is consulted
        here explicitly because the derived names ``<PROVIDER>_KEY_<ALIAS>`` are
        not statically declared pydantic fields, so ``pydantic-settings`` cannot
        load them. Without it a developer's usual local-secret store would
        silently stop working for keys.

        **An environment variable matching the convention but not declared is
        ignored.** Otherwise a stray ``GOOGLE_KEY_SOMETHING`` in a developer's
        shell would silently join the pool, and CONSTITUTION §6.1's cap would be
        unenforceable against the environment it is meant to constrain.

        Args:
            managed_pairs: ``(provider, alias)`` pairs backed by a managed
                database record. These may omit their environment variable; an
                empty placeholder is returned for them, and any environment
                material that does exist is still returned so that deleting the
                managed record can restore the environment bootstrap key.

        Returns:
            Key material keyed by ``(provider, provider_id)`` then alias.

        Raises:
            ConfigError: If a declared alias has no corresponding environment
                variable and is not managed. The message names the **alias and
                variable only** — never a value, which does not exist yet, and
                never the value of any other credential.
        """
        managed = set(managed_pairs or ())
        dotenv_values = _read_dotenv_values()
        resolved: dict[tuple[str, str], dict[str, SecretStr]] = {}
        for entry in self.models:
            slots: dict[str, SecretStr] = {}
            for alias in entry.key_aliases:
                variable = key_env_var(entry.provider, alias)
                material = os.environ.get(variable) or dotenv_values.get(variable)
                if not material:
                    if (entry.provider, alias) in managed:
                        slots[alias] = SecretStr("")
                        continue
                    raise ConfigError(
                        f"Model '{entry.id}' declares key alias '{alias}', but no "
                        f"environment variable {variable} is set. Set it to the key "
                        "material for this slot. Secrets are read from the environment "
                        "only and must never be placed in config.yaml (CONSTITUTION 9.2)."
                    )
                slots[alias] = SecretStr(material)
            resolved[(entry.provider, entry.provider_id)] = slots
        return resolved

    def resolve_advisory_key_material(self) -> dict[str, SecretStr]:
        """Resolve dedicated advisory credentials from derived env names only.

        Returns an empty mapping when ``advisory`` is absent. Never consults
        chat-provider environment variables, ``KeyManager`` or ``SecretStore``,
        and never falls back between aliases (spec §3, ADR-0017).
        """
        if self.advisory is None:
            return {}
        dotenv_map = _read_dotenv_values()
        resolved: dict[str, SecretStr] = {}
        for alias in self.advisory.key_aliases:
            variable = advisory_key_env_var(self.advisory.provider, alias)
            material = os.environ.get(variable) or dotenv_map.get(variable)
            if not material or not material.strip():
                raise ConfigError(
                    f"Advisory stage declares key alias '{alias}', but no non-empty "
                    f"environment variable {variable} is set. Dedicated advisory "
                    "credentials are environment-only and never reuse chat provider "
                    "keys (spec §3, ADR-0017)."
                )
            resolved[alias] = SecretStr(material)
        return resolved

    _config_mtime: int = PrivateAttr(default=0)

    @property
    def config_mtime(self) -> int:
        """When the configuration file behind this instance was last modified.

        Captured once by :func:`load_config` rather than computed per request.
        ``GET /v1/models`` reports it as every model's ``created`` (B5), and the
        value has to describe the configuration the router actually loaded: a
        per-request ``stat()`` would drift from a model list that was frozen at
        startup, so the listing would claim to have changed when nothing the
        router serves had.

        ``0`` means "not loaded from a file" -- an instance constructed directly,
        or a file that vanished between being read and being stat-ed.
        """
        return self._config_mtime

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Order the sources so environment variables outrank ``config.yaml``."""
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            YamlConfigSource(settings_cls),
            file_secret_settings,
        )


class YamlConfigSource(PydanticBaseSettingsSource):
    """Read ``config.yaml`` into a settings source, rejecting secrets."""

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls)
        self._path = _resolve_config_path()

    @property
    def path(self) -> Path:
        """The file this source reads."""
        return self._path

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        """Unused: this source supplies a whole mapping, not per-field values."""
        raise NotImplementedError

    def __call__(self) -> dict[str, Any]:
        data = self._read_yaml()
        _reject_secret_fields(data, self._path)
        self._reject_unknown_keys(data)
        return data

    def _read_yaml(self) -> dict[str, Any]:
        try:
            raw = self._path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"Unable to read configuration file '{self._path}': {exc}") from exc

        try:
            data = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            raise ConfigError(
                f"Configuration file '{self._path}' is not valid YAML: {exc}"
            ) from exc

        if data is None:
            raise ConfigError(f"Configuration file '{self._path}' is empty.")
        if not isinstance(data, dict):
            raise ConfigError(
                f"Configuration file '{self._path}' must contain a mapping at the top level, "
                f"found {type(data).__name__}."
            )
        return data

    def _reject_unknown_keys(self, data: dict[str, Any]) -> None:
        """Reject unknown top-level keys so a typo fails fast instead of being ignored."""
        known = set(self.settings_cls.model_fields)
        unknown = sorted(key for key in data if key not in known)
        if unknown:
            expected = ", ".join(sorted(known))
            raise ConfigError(
                f"Configuration file '{self._path}' contains unknown key(s): "
                f"{', '.join(unknown)}. Expected keys: {expected}."
            )


def _reject_secret_fields(value: Any, path: Path) -> None:
    """Reject secret-named keys and ``${VAR}`` references anywhere in the document."""
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and key.lower() in _FORBIDDEN_YAML_KEYS:
                raise ConfigError(
                    f"Configuration file '{path}' must not define '{key}'. Secrets are read "
                    "from environment variables only and must never be committed to "
                    "config.yaml (spec 6, CONSTITUTION 9.2)."
                )
            _reject_secret_fields(item, path)
    elif isinstance(value, list):
        for item in value:
            _reject_secret_fields(item, path)
    elif isinstance(value, str) and _PLACEHOLDER in value:
        raise ConfigError(
            f"Configuration file '{path}' contains an environment variable reference "
            f"('{value}'). References are not supported: read secrets from environment "
            "variables instead (spec 6)."
        )


def _read_dotenv_values() -> dict[str, str]:
    """Read ``.env`` as a fallback source for derived key variables.

    A missing or unparseable ``.env`` yields an empty mapping rather than an
    error: it is an uncommitted convenience file, and its absence must not stop a
    deployment that supplies everything through the process environment.
    """
    try:
        return {name: value for name, value in dotenv_values(DOTENV_FILENAME).items() if value}
    except OSError:
        return {}


def _resolve_config_path(path: str | Path | None = None) -> Path:
    """Resolve the configuration file location.

    Precedence: explicit argument, then ``ROUTER_CONFIG_PATH``, then
    ``./config.yaml``.
    """
    if path is not None:
        return Path(path)
    override = _config_path_override.get()
    if override is not None:
        return override
    from_env = os.environ.get(CONFIG_PATH_ENV_VAR)
    if from_env:
        return Path(from_env)
    return Path(DEFAULT_CONFIG_FILENAME)


def validate_advisory_cross_fields(config: Config, *, context: str = "configuration") -> None:
    """Enforce cross-field advisory invariants for both startup and Admin snapshots."""
    if config.advisory is None:
        return

    decision_ids = {(config.advisory.provider, config.advisory.model)}
    if config.advisory.fallback_model is not None:
        decision_ids.add((config.advisory.provider, config.advisory.fallback_model))
    for model in config.models:
        if (model.provider, model.provider_id) in decision_ids:
            raise ConfigError(
                f"{context}: chat model '{model.id}' collides with advisory decision model "
                f"'{model.provider_id}'. Decision models must remain isolated from chat models "
                "(spec §2, ADR-0017)."
            )

    if config.advisory.selection_policy == "cheapest_adequate":
        if config.routing is None:
            raise ConfigError(
                f"{context}: advisory selection_policy 'cheapest_adequate' requires a 'routing' "
                "block with positive weights.cost (spec §3)."
            )
        if config.routing.weights.cost is None or config.routing.weights.cost <= 0:
            raise ConfigError(
                f"{context}: advisory selection_policy 'cheapest_adequate' requires positive "
                "routing.weights.cost (spec §3)."
            )
        missing_cost = [
            m.id
            for m in config.models
            if m.routing is not None and (m.routing.cost is None or m.routing.cost <= 0)
        ]
        if missing_cost:
            raise ConfigError(
                f"{context}: advisory selection_policy 'cheapest_adequate' requires positive "
                f"routing.cost on every eligible 'free' candidate; missing/invalid on: "
                f"{', '.join(missing_cost)}."
            )
    elif config.advisory.selection_policy == "quality_first" and config.routing is not None:
        w = config.routing.weights
        if (w.quality + w.tool_support + w.latency) <= 0:
            raise ConfigError(
                f"{context}: advisory selection_policy 'quality_first' ignores weights.cost, "
                "so at least one of quality, tool_support, or latency must be positive (spec §3)."
            )


def load_config(path: str | Path | None = None, *, resolve_keys: bool = True) -> Config:
    """Load and validate configuration, or raise :class:`ConfigError`.

    Args:
        path: Optional explicit configuration file location.
        resolve_keys: Whether to require a key for every declared alias.
            Startup passes ``True`` so a missing credential aborts the process
            rather than surfacing as a 401 on the first request. Tests that are
            about the YAML schema rather than credentials pass ``False``.

    Raises:
        ConfigError: If the file is missing or unreadable, is not valid YAML,
            contains a secret, contains an unknown key, fails validation, or --
            when ``resolve_keys`` -- a declared alias has no key material.
    """
    resolved = _resolve_config_path(path)
    token = _config_path_override.set(resolved)
    try:
        config = Config()
    except ValidationError as exc:
        raise ConfigError(_format_validation_error(exc, _model_ids_by_index(resolved))) from exc
    finally:
        _config_path_override.reset(token)

    config._config_mtime = _modified_at(resolved)

    if config.routing is not None:
        # Cross-field policy check lives here rather than in a model validator:
        # ``Config`` is also constructed directly (tests, embedding), and a
        # settings source may supply ``routing`` while the caller supplies
        # ``models``. Startup is the point at which the two must agree, and a
        # policy with nothing to score could never serve ``free`` (spec §9, R10).
        if not any(model.routing is not None for model in config.models):
            raise ConfigError(
                f"Configuration file '{resolved}': routing policy is configured, but no "
                "model declares routing priors. At least one model must configure a "
                "'routing' block with quality and latency_ms, otherwise 'free' could "
                "never be served (spec §9, R10)."
            )

        unconfigured = [m.id for m in config.models if m.routing is None]
        if unconfigured:
            logger.warning(
                "model_routing_unconfigured: models %s have no routing priors and will "
                "be excluded from 'free' selection",
                ", ".join(unconfigured),
            )

    validate_advisory_cross_fields(config, context=f"Configuration file '{resolved}'")

    if resolve_keys:
        config.resolve_key_material()
        if config.advisory is not None:
            config.resolve_advisory_key_material()
    return config


def _modified_at(path: Path) -> int:
    """The file's modification time in whole seconds, or ``0`` if unreadable.

    Captured here rather than in the route because the model list is frozen at
    load: reporting a later mtime would claim the listing had changed when the
    served configuration had not.
    """
    try:
        return int(path.stat().st_mtime)
    except OSError:
        return 0


def _model_ids_by_index(path: Path) -> dict[int, str]:
    """Map a ``models.<index>`` path component to the model's declared id.

    Pydantic reports a location such as ``models.0.capabilities``. An operator's
    configuration has model ids, not positions, and the id is the only part of
    that path they can search for. The document is read again here, but only on
    the error path, so a successful load is unchanged.

    Any failure is swallowed: a diagnostic must never mask the validation error
    it exists to explain.
    """
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    if not isinstance(document, dict):
        return {}
    entries = document.get("models")
    if not isinstance(entries, list):
        return {}

    ids: dict[int, str] = {}
    for index, entry in enumerate(entries):
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            ids[index] = entry["id"]
    return ids


def _format_validation_error(
    exc: ValidationError, model_ids: Mapping[int, str] | None = None
) -> str:
    """Render a validation failure for a human operator.

    Only the location and the message are reported. Pydantic's ``input`` value
    is deliberately omitted so that a malformed secret can never be echoed into
    logs or a crash message.

    A location under a model is rewritten from the list index to the model id,
    because "models.0.capabilities" does not tell an operator which model to fix.
    """
    problems = []
    for error in exc.errors():
        parts: list[object] = list(error["loc"])
        if (
            len(parts) >= 2
            and parts[0] == "models"
            and isinstance(parts[1], int)
            and model_ids is not None
            and parts[1] in model_ids
        ):
            parts = [f"models[{model_ids[parts[1]]}]", *parts[2:]]
        location = ".".join(str(part) for part in parts) or "<root>"
        problems.append(f"  - {location}: {error['msg']}")
    detail = "\n".join(problems)
    return f"Invalid router configuration:\n{detail}"
