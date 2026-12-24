# ADR-0019: Declarative Provider Templates, Generic OpenAI-Compatible Adapter, and Config-Driven Quota Resets

**Date:** 2026-12-22
**Status:** Accepted
**Driver:** Robert Gibb
**Related:** `specs/009-extensible-provider-platform/spec.md` § 5 Declarative
`ProviderTemplate` and `OpenAICompatibleAdapter`, § 5.1 Provider template catalog
and registration lifecycle, § 6 Config-driven wall-clock quota resets, § 7
Provider eligibility checklist and conservative compliance, § 8 Provider health
check runner and enablement gate;
`specs/009-extensible-provider-platform/plan.md` § Provider Platform Architecture;
ADR-0002 (env-only secrets), ADR-0003 (key pool and compliance caps),
ADR-0008 (capability provenance and fail-closed)

## 1. Context

`src/free_router/providers/base.py` currently hardcodes
`supported_providers() -> frozenset({"google", "mistral"})` and dispatches via a
`match` statement to hand-written `GoogleAdapter` and `MistralAdapter` classes.
Adding each new OpenAI-compatible free-tier provider (Groq, Cerebras, SambaNova,
OpenRouter, Z.ai) would otherwise require duplicating HTTP transport, SSE
streaming, error classification, tool calling, vision, and structured-output
translation code.

At the same time, three invariants from `CONSTITUTION.md` and earlier ADRs must
remain intact:

- **Compliance caps live in code, not config** (`CONSTITUTION.md` §6.1,
  ADR-0003): `_KEY_CAPS` in `src/free_router/core/config.py` defaults unlisted
  providers to a maximum of `2` keys until a documented terms-of-service (TOS)
  review explicitly permits pooling.
- **No silent spend or unverified assumptions** (`CONSTITUTION.md` §2.1,
  ADR-0008): provider templates must not fabricate quota limits or capabilities
  as verified; missing credentials fail startup for *enabled* models; unknown
  provider terms default to conservative compliance mode.
- **Generic quota dimensions** (`src/free_router/quota/dimensions.py`):
  `WindowReset.FIXED` currently resets against an arbitrary monotonic-clock
  epoch offset rather than a wall-clock boundary (such as midnight
  `America/Los_Angeles` or midnight `UTC`). Issue #41 asks whether
  provider-specific quota/reset rules should be config-driven or code-driven.

## 2. Decision

**M7 introduces a declarative `ProviderTemplate` catalog whose
`openai_compatible` entries are registered as disabled managed snapshot copies
and executed by a single generic `OpenAICompatibleAdapter`, keeps non-OpenAI
providers on custom adapters, makes wall-clock quota resets config-driven
extensions to `QuotaDimension`, enforces a code-owned conservative pacing floor
for unknown/prohibited pooling policies, and gates enabling a disabled provider
on a current-process health-check pass.**

1. **Two-tier adapter model and registered-provider lifecycle.**
   - `protocol: "openai_compatible"` providers are defined purely through a
     declarative `ProviderTemplate` (YAML/Pydantic, `extra="forbid"`, strict) and
     executed by one generic `OpenAICompatibleAdapter` that generalizes the
     existing OpenAI-style translation already proven in `MistralAdapter`.
   - `protocol: "custom"` providers (such as `google`/`mistral`) continue to map
     to a registered Python `ProviderAdapter` subclass and are metadata-only
     template references; they are not registrable through the template endpoint.
   - Packaged YAML under `src/free_router/providers/template_definitions/*.yaml`
     (plus optional operator catalog directory `ROUTER_TEMPLATES_DIR`) is
     read-only discovery input. Catalog entries alone are not supported providers
     and cannot route traffic.
   - `POST /admin/v1/providers` registers a catalog `openai_compatible` template
     as a **disabled** provider into `managed_configs`
     (`resource_type = "provider_template"`), storing a full validated snapshot
     copy of the template. Registration creates no keys and no model records.
     Later edits to the catalog file do not affect the registered snapshot.
     Re-registration requires the provider to be disabled, replaces the snapshot,
     keeps the provider disabled, and clears any health-check pass.
   - M7 lifecycle is enable/disable only through `PUT /admin/v1/providers/{provider}`;
     there is no provider delete endpoint. Disabling preserves keys, models, and
     the registration snapshot across restart; existing model overrides remain
     deletable through the existing model endpoint.
   - `supported_providers()` and `build_adapter()` resolve both registered custom
     adapters and registered `openai_compatible` snapshots dynamically, without
     altering router core logic (`CONSTITUTION.md` §4.1).
2. **No secrets or compliance bypasses in templates; mandatory conservative pacing.**
   - `ProviderTemplate` carries **no** API key values, **no** arbitrary
     environment-variable names (ADR-0002's derived `<PROVIDER>_KEY_<ALIAS>` rule
     still governs env slots), and **no** key-cap overrides (`_KEY_CAPS` remains
     in code, defaulting unlisted providers to `2`).
   - `compliance.pooling_policy` defaults to `"unknown"` and accepts only
     `unknown | prohibited | permitted`. Every template provider dispatches
     through a shared in-memory per-provider pacer owned by the runtime/dispatcher
     (not per-request adapter instances) covering attempts, retries, and
     health-check probes.
   - For `unknown` or `prohibited` pooling policies, Conservative Compliance Mode
     enforces `max(template.compliance.min_request_interval_ms,
     CONSERVATIVE_MIN_REQUEST_INTERVAL_MS)`, where the code constant is non-zero
     (1,000 ms in M7) and cannot be lowered by a template. A template therefore
     cannot disable pacing by setting `min_request_interval_ms: 0`. Only an
     explicitly reviewed `permitted` provider may run without mandatory pacing
     (while still honoring a positive configured interval). Existing reviewed
     `google`/`mistral` adapter behavior is unchanged.
   - Templates may declare optional static extra HTTP headers limited to an
     explicit safe allowlist (no credential substitution) and narrow
     OpenAI-compat quirk flags (for example, streaming `include_usage` behavior,
     `temperature` ceiling metadata, error envelope variant, and optional
     `GET /models` discovery path).
3. **Templates ship disabled by default with honest, enum-specific provenance.**
   - Pre-configured templates for candidate providers (**Groq**, **Cerebras**,
     **SambaNova**, **OpenRouter**, **Z.ai**) are packaged as template
     definitions rather than active entries in shipped `config.yaml`, so default
     startup and `make test-hermetic` remain credential-free.
   - Provenance vocabularies are not conflated: capability values are
     `published | measured | assumed` (`published`/`measured` require a recorded
     `source`; `assumed` forbids one and never satisfies hard requirement
     filters per ADR-0008), while quota dimension values are
     `published | measured | placeholder`. Unverified templates use `assumed`
     capabilities and `placeholder` quotas.
   - Optional `SuggestedModel` entries are strict advisory UI prefill only;
     registration never creates model records from them or from template defaults.
     The operator confirms/edits values and saves through the existing model API.
   - Enabling a provider for pooled-key routing requires completing the
     per-provider eligibility/TOS checklist (`ROADMAP.md` §2 principle 8) and
     passing the health check runner in the current process.
4. **Config-driven wall-clock quota resets (no code plugins).**
   - Extend `QuotaDimension` with optional wall-clock reset fields permitted only
     when `reset == WindowReset.FIXED` **and** `window_seconds == 86400`:
     `reset_timezone` (validated IANA tz name via `zoneinfo.ZoneInfo`, e.g.,
     `"UTC"`, `"America/Los_Angeles"`) and `reset_time_of_day` (`"HH:MM"`,
     requires `reset_timezone`, defaults to `"00:00"` when timezone is set).
     Either field on `ROLLING`, on non-86400 `FIXED` windows, or a time-of-day
     without timezone is rejected.
   - When specified, live fixed-window accounting uses the half-open local
     wall-clock bucket `[start, end)` for `used()`, `has_room()`,
     `snapshot_usage()`, `available()`, `daily_requests_exhausted()`, bucket
     lookup, and `prune()`. Boundary calculation converts local calendar dates
     through `ZoneInfo` and back to UTC, so a spring-forward day is 23 hours and a
     fall-back day is 25 hours; `prune()` retains entries whose wall timestamp is
     at or after the current bucket start so a 25-hour day never drops live usage.
     Nonexistent target times advance to the first valid instant and ambiguous
     target times use the earlier occurrence deterministically.
   - Persist/restore the computed UTC `reset_at` boundary and wall-clock entry
     timestamps through the existing `quota_windows` table with no schema
     change: usage before a boundary survives restart, usage after the boundary
     restores as an empty bucket, and mismatched boundaries are discarded.
     Reconfiguring timezone/time-of-day starts a fresh dimension identity.
   - Add `tzdata` as a runtime dependency so IANA timezone data is guaranteed in
     `python:3.13-slim`, which may ship without system zoneinfo files.
   - When neither field is set on a `FIXED` window, existing documented
     monotonic-epoch behavior remains unchanged for backward compatibility.
     Code-driven per-provider quota/reset plugins are **not** introduced in M7.
5. **Existing `MistralAdapter` compatibility.**
   - `MistralAdapter` remains supported and passes all existing tests unchanged;
     it may optionally share helpers with `OpenAICompatibleAdapter` or delegate
     to it only when regression parity is proven, avoiding unnecessary churn in
     M7's core proxy path.
6. **Health check runner gates enablement (process-local).**
   - A structured health check runner validates a registered provider (template
     schema, credentials, optional model listing, minimal unary completion, and
     optional streaming / tool-call probes) and returns a secret-free report with
     per-stage status, latency, safe error category, and `gating_eligible`.
     `overall_status` is `pass` only when the mandatory stages
     (`template_valid`, `credentials_present`, `unary_completion`) execute and
     pass and every requested stage passes; `warn` when no stage failed but the
     run cannot authorize enablement; `fail` on any executed failure.
   - Probes are explicitly operator-triggered (never automatic on startup or
     `/health`), enforce strict $0 free-tier targets, use the same adapter/pacing
     path as real traffic, and report minimal estimated quota usage clearly.
     `bypass_cooldown` is the only bypass flag and permits probes during an active
     cooldown without bypassing credentials, `_KEY_CAPS`, template validation,
     strict-$0 rules, or pacing.
   - `PUT /admin/v1/providers/{provider}` with `enabled: true` is allowed only if
     the provider is already enabled in the current effective snapshot (preserving
     M6/config-enabled providers without a retroactive check) or the current
     process holds a matching `gating_eligible` pass for its provider definition
     identity (registered template snapshot digest or built-in custom adapter
     identity) and current key-metadata state. A newly registered or
     disabled provider must pass a health check in the current process before
     first/re-enablement. The pass is held in memory on `app.state` (lost on
     restart) and invalidated by template re-registration or any key
     create/rotate/status/delete mutation for that provider. It survives
     disable→enable within one process. Health checks never enable a provider
     automatically, and there is no API bypass flag. A blocked enable returns
     `409 health_check_required` and is audited as a rejected `provider.update`.

## 3. Reasoning

**Answers #41 cleanly: config-only works for OpenAI-compatible providers, not for
every provider.** Groq, Cerebras, SambaNova, OpenRouter, and Z.ai expose
OpenAI-compatible `/chat/completions` APIs with minor quirks (base URL, optional
headers, streaming usage options, rate-limit headers, error messages). A small,
closed set of declarative quirk flags covers them cleanly in <30 minutes without
copy-pasting 700-line adapter files, while genuinely custom protocols (like
Gemini) stay isolated in explicit Python adapters rather than forcing an
unmaintainable "universal protocol DSL."

**Keeps compliance and security invariants unbypassable.** Putting key caps or
secret env var names inside editable YAML templates would let a template edit
violate `CONSTITUTION.md` §6.1 or ADR-0002. Keeping those in code preserves the
existing security posture as the provider ecosystem grows. Likewise, making the
conservative pacing floor a code constant for `unknown`/`prohibited` pooling
policies means a template cannot opt itself out of `CONSTITUTION.md` §6.1 pacing
by declaring a zero interval; reviewed `permitted` providers remain the explicit
exception.

**Snapshot copies keep registrations reproducible and auditable.** Storing a
validated template copy in `managed_configs` when the operator registers a
provider means packaged template updates cannot silently change an enabled
provider's endpoint, headers, quirks, or compliance metadata across an upgrade.
Re-registration is an explicit, audited, disabled-only operation.

**Avoids plugin complexity for quota resets.** Real free-tier reset behaviors
observed across candidates are rolling windows (`s`/`m`/`h`) and fixed
wall-clock calendar resets (e.g., midnight UTC or midnight Pacific). Two optional
fields on `QuotaDimension` using Python's stdlib `zoneinfo` handle those
deterministically and serialize cleanly into the Admin API, Web UI, and SQLite
without loading arbitrary provider plugin code. Bundling `tzdata` guarantees the
same DST behavior inside the slim container image as on developer machines.

**Preserves hermetic CI and default startup.** Shipping candidate templates
separately from enabled `config.yaml` models ensures adding five templates never
demands five live API keys at startup or breaks `make test-hermetic`.

## 4. Alternatives Considered

**Hand-written adapter class per provider.** Rejected: high duplication across
five OpenAI-compatible APIs and misses #33's goal of onboarding a new
OpenAI-compatible provider via configuration alone in under 30 minutes.

**Config-only templates with no generic adapter.** Rejected: would still require
writing Python adapter code for every single provider, failing #41's acceptance
criterion.

**Arbitrary code-driven quota/reset plugin interface.** Rejected: introduces
dynamic code loading/registration complexity without a demonstrated limit shape
beyond rolling windows and fixed wall-clock boundaries (plus existing
`Retry-After` handling).

**Generic "universal HTTP/JSON mapping" DSL for non-OpenAI providers.**
Rejected: premature abstraction (`docs/SDD_WORKFLOW.md` §24); custom Python
adapters remain clearer and easier to test for non-OpenAI wire formats.

**Putting `key_cap` and `env_var_name` inside `ProviderTemplate`.** Rejected:
violates ADR-0002 and `CONSTITUTION.md` §6.1 by moving security/compliance
constraints from reviewed code into editable configuration.

**Enabling candidate templates automatically in `config.yaml`.** Rejected:
breaks credential-free startup, violates `ROADMAP.md` §2 principle 8 (TOS review
before enabling), and risks unverified capabilities or quotas.

**Reading catalog template files directly at runtime instead of registration
snapshots.** Rejected: editing a packaged YAML on upgrade could silently change an
already-enabled provider, and listing files as routable providers would bypass
the explicit registration/audit step. Catalog entries remain discovery inputs
until registered.

**Advisory-only health checks with an optional policy flag.** Rejected: leaves
the first enable of an unvalidated provider one accidental click away and creates
two divergent enablement paths. Existing M6/config-enabled providers are preserved
by checking already-enabled state rather than forcing a retroactive probe.

**A `permitted`-by-default or template-zero pacing policy.** Rejected: an
unreviewed or prohibited provider could disable request pacing from YAML. The
code-owned floor only relaxes for explicitly reviewed `permitted` templates.

## 5. Consequences

### Positive

- **Fast OpenAI-compatible onboarding:** adding a compliant OpenAI-compatible
  provider becomes a validated template registration snapshot + credentials +
  model overrides + health check + explicit enable, not a new adapter module.
- **Honest quota resets:** midnight-Pacific / midnight-UTC daily limits can be
  expressed accurately in configuration using stdlib `zoneinfo` and `tzdata`,
  including DST 23/25-hour days across live accounting, pruning, and restart.
- **Unchanged router core:** eligibility, capability filtering, quota
  reservation, and quality-first scoring stay provider-agnostic.
- **Clear separation between verified and draft templates:** live-validated
  templates (Groq, Cerebras, SambaNova) are distinguished explicitly from
  draft/unverified templates (OpenRouter, Z.ai), and provenance uses each enum's
  own vocabulary.
- **Reproducible provider registrations:** snapshot copies isolate active
  providers from catalog edits and survive restart; disable preserves keys,
  models, and registration while blocking routing.

### Negative / Trade-offs

- **Closed quirk flags may occasionally fall short.** If a provider diverges
  substantially from OpenAI chat completions, it must be promoted to a
  `protocol: "custom"` Python adapter rather than contorting the template schema.
- **Safe header allowlist limits exotic auth schemes.** Providers needing
  non-Bearer auth or custom signing require a custom adapter.
- **No automatic discovery/enablement on startup.** Operators explicitly review
  TOS, register the provider, configure credentials and models, run the health
  check, and enable the provider. A health-check pass is process-local, so a
  disabled provider must be re-checked after a router restart before
  re-enablement.
- **No provider delete in M7.** Registrations accumulate in `managed_configs` by
  design to preserve audit history and avoid destructive cleanup of keys/models;
  disabling is the supported off switch.
- **Wall-clock reset changes `FIXED` semantics only when configured**, so
  operators migrating existing fixed dimensions must opt in explicitly.
- **Unknown/prohibited providers are paced by default.** This can reduce request
  throughput compared with an unpaced provider, which is the intended
  conservative-compliance trade-off.

## 6. Verification

Discharged when:

1. A declarative `ProviderTemplate` and `SuggestedModel` schema validate
   OpenAI-compatible and custom provider definitions with strict unknown-key
   rejection, safe header allowlist, no secret/env/key-cap fields, and
   enum-specific provenance (`Capabilities` `published|measured|assumed`,
   `QuotaDimension` `published|measured|placeholder`).
2. `OpenAICompatibleAdapter` passes unit tests (fake HTTP transport) for unary,
   streaming, tools, vision, structured output, error classification,
   `Retry-After`, and quirk flags. The shared `ProviderPacer` enforces the
   non-zero `CONSERVATIVE_MIN_REQUEST_INTERVAL_MS` floor for `unknown` and
   `prohibited` templates even when they declare `min_request_interval_ms: 0`,
   skips artificial delay for `permitted` templates without a positive interval,
   and does not alter existing `google`/`mistral` behavior.
3. Provider registration/lifecycle tests prove `POST /admin/v1/providers`
   registers only a disabled snapshot copy with no keys/models; catalog edits do
   not mutate the snapshot; re-registration requires disabled state and replaces
   the snapshot; `protocol: custom` is not registrable; no provider delete
   endpoint exists; disabling preserves keys/models/snapshot across restart; and a
   synthetic OpenAI-compatible provider works end-to-end without modifying
   `core/routing.py` or writing an adapter class.
4. `QuotaDimension` wall-clock reset tests cover UTC and DST-transitioning IANA
   timezones (`America/Los_Angeles`, 23-hour spring-forward and 25-hour fall-back
   days) across live `used()`/`has_room()`/`snapshot_usage()`/`available()`/
   `daily_requests_exhausted()`, `prune()` retaining all 25-hour-day entries,
   export/import restart before and after a boundary without `quota_windows`
   schema changes, dimension reconfiguration identity, rejection of invalid field
   combinations, and legacy `FIXED` backward compatibility. A container smoke test
   resolves `America/Los_Angeles` via bundled `tzdata`.
5. Health check runner validates config, credentials, unary completion, streaming,
   and tools; enforces the process-local enablement gate (`409
   health_check_required` for disabled/new providers without a current-process
   pass, already-enabled M6 providers unaffected, pass invalidated on restart,
   re-registration, or key mutation, no bypass flag, `bypass_cooldown` only
   affects cooldown); never auto-enables or leaks secrets; and returns `warn`/`fail`
   according to the dedicated stage semantics.
6. Pre-configured templates exist for Groq, Cerebras, SambaNova, OpenRouter, and
   Z.ai (disabled by default, draft where unverified); TOS/eligibility checklists
   are documented; live validation outcomes are recorded for Groq, Cerebras, and
   SambaNova; and `make test-hermetic` stays green with no provider credentials
   set.
