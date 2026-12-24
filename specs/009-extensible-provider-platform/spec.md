# M7: Extensible Provider Platform & Web UI

**Feature ID:** `009-extensible-provider-platform`
**Milestone:** M7 — Extensible Provider Platform & Web UI (Epic #31, milestone #8)
**Planning issue:** #41 *(GitHub parent: #31; note issue body text erroneously references #1)*
**Child issues:** #32 (Web Management Dashboard UI), #33 (Streamlined Provider Onboarding Framework & Capability Templates)
**Design ADRs:** ADR-0018 (content-free Web UI shell consuming Admin API at `/admin`), ADR-0019 (declarative provider templates, generic OpenAI-compatible adapter, and config-driven quota resets)

## Purpose

Make provider/model administration and future provider expansion substantially
easier by delivering:

1. a responsive, single-operator Web Management Dashboard UI backed exclusively
   by `/admin/v1/*`, including an explainable routing decision explorer and
   focused single-user analytics; and
2. a streamlined provider onboarding framework using declarative
   `ProviderTemplate` definitions, a generic `OpenAICompatibleAdapter`,
   config-driven wall-clock quota resets, per-provider TOS/eligibility checklists,
   and an explicit provider health check runner.

All core routing semantics, the strict $0 spend invariant (`CONSTITUTION.md`
§2.1), privacy-by-default rules (`CONSTITUTION.md` §9.1), and M6's Admin API
security boundaries remain unchanged.

## Scope

M7 specifies and implements:

- **Admin API extensions** under `/admin/v1/*` required by the Web UI and
  provider platform so that neither the UI nor automation bypasses the API:
  - queryable routing decision history with `request_id`, candidate scores,
    weighted contributions, observed inputs, and exclusion/rejection reasons;
  - server-side simulated ranking preview for interactive weight tuning;
  - time-windowed single-user analytics rollups (`1h`, `24h`, `7d`, `30d`);
  - provider template catalog listing/inspection, snapshot-copy provider
    registration (disabled, provider only), and explicit provider health check
    execution with enablement gating.
- **Web Management Dashboard UI** mounted at `/admin` (content-free
  Jinja2-rendered shell and screen skeletons + vendored HTMX + minimal vanilla
  JS/CSS; zero Node build stage):
  - token-entry auth gate (`sessionStorage`, `Authorization: Bearer`);
  - Overview dashboard (active providers, remaining quota gauges, request rates,
    cooldown/breaker status);
  - Key Management screen (add, rotate, enable/disable, delete, key-ring status);
  - Provider & Model Registry management (including capability provenance and
    candidate template onboarding);
  - Quota & Cooldown configuration and live headroom visibility;
  - Routing Policy Editor (interactive weight sliders, latency ceiling,
    fallbacks, server-side simulated ranking preview);
  - Explainable Routing Decision Explorer (search by `request_id`, model,
    provider, outcome, time range; inspect candidate scoring breakdowns and
    rejection reasons);
  - Audit Log viewer (read-only filtered listing and explicit retention prune).
- **Extensible provider platform:**
  - declarative `ProviderTemplate` schema (strict, secret-free, compliance-safe);
  - generic `OpenAICompatibleAdapter` supporting unary, streaming, tools, vision,
    structured output, error classification, `Retry-After`, and explicit quirk
    flags;
  - dynamic adapter resolution for `openai_compatible` templates alongside
    `custom` Python adapters (`GoogleAdapter`, `MistralAdapter`);
  - config-driven wall-clock quota reset fields on `QuotaDimension`
    (`reset_timezone`, `reset_time_of_day`);
  - per-provider eligibility / TOS checklist enforcing conservative compliance
    mode (`CONSTITUTION.md` §6.1);
  - operator-triggered provider health check runner validating config, auth,
    connectivity, unary completion, streaming, and tool calling before enabling
    a provider in the active pool;
  - pre-configured candidate templates for **Groq**, **Cerebras**, **SambaNova**,
    **OpenRouter**, and **Z.ai** (shipped disabled by default), with live
    free-tier validation outcomes recorded for Groq, Cerebras, and SambaNova;
  - developer guide for authoring templates and custom third-party adapters.
- **Target workflow documentation** for optional guided provider onboarding
  (`ROADMAP.md` M7), distinguishing what can be assisted from what always
  requires manual verification.

### Numbering note

`specs/008-decision-model-advisory-routing/`, `ADR-0016`/`ADR-0017`, and tasks
`T131–T152` are claimed on branch `M8-Batch0-Design`. M7 therefore uses
`specs/009-extensible-provider-platform/`, `ADR-0018`/`ADR-0019`, and tasks
`T153+` on branch `M7-Batch0-Design` (branched from `main`) so both milestones
merge cleanly without collisions.

## Clarifications Recorded

| ID | Topic | Decision | Status |
| :--- | :--- | :--- | :--- |
| **C1** | Branch & numbering | Branch `M7-Batch0-Design` from `main`; use `specs/009-extensible-provider-platform/`, `ADR-0018`, `ADR-0019`, and `T153+`. | Confirmed |
| **C2** | UI stack & mount path | Jinja2-rendered content-free HTML shell and static screen skeletons + vendored HTMX + minimal vanilla JS/CSS served by FastAPI at `/admin` (no Node build stage in `Dockerfile`, no external CDNs). All operational data loads from `/admin/v1/*`. | Confirmed |
| **C3** | Browser authentication | Operator pastes the existing Admin API bearer token into an auth gate; stored in `sessionStorage` (tab-scoped) and sent as `Authorization: Bearer <token>`. No cookie/session table added. | Confirmed |
| **C4** | Config-only templates vs adapter code (#41 Q1) | Yes for OpenAI-compatible providers via a single generic `OpenAICompatibleAdapter` + declarative `ProviderTemplate`. Non-OpenAI protocols stay on custom Python adapters. New templates ship disabled by default until TOS review + credentials exist. | Confirmed |
| **C5** | Quota/reset structure (#41 Q3) | Config-driven extensions on `QuotaDimension` (`reset_timezone`, `reset_time_of_day` for `FIXED` windows using stdlib `zoneinfo`). No code-driven quota/reset plugin system. | Confirmed |
| **C6** | Guided onboarding scope (#41 Q2) | Treated as a target workflow / convenience, not guaranteed full automation. Automated steps are template pre-fill, optional `GET /models` listing where supported, and the health check probe; TOS approval, capability verification/provenance, free-tier limit confirmation, and final enablement require explicit operator confirmation. | Recorded (per `ROADMAP.md` M7 & #41) |
| **C7** | Single-user analytics scope (#41 Q4) | Focused operational analytics only: request counts, success/error rates, outcome breakdown, p50/p95 or average latency, token reservation vs actual error ratios over selectable windows (`1h`, `24h`, `7d`, `30d`), plus live cooldown/breaker and quota headroom views. No billing, multi-user, or BI dashboards. | Confirmed |
| **C8** | Routing Decision Explorer backing store | Add nullable `request_id` to `telemetry_observations` and enrich persisted `decision` snapshots with `contributions`, `excluded` reasons, and `observed` metadata (backward-compatible with older M5/M6 rows). Expose read-only query/detail endpoints under `/admin/v1/decisions`. | Confirmed |
| **C9** | Policy Editor ranking preview | Add server-side `POST /admin/v1/routing/preview` executing `core/routing.py` against proposed weights/latency ceiling and current snapshot/observations (or caller-specified hypothetical request requirements). No scoring math in client-side JS. | Confirmed |
| **C10** | Live free-tier validation scope (#33) | Require recorded live free-tier validation for **Groq**, **Cerebras**, and **SambaNova**. Ship **OpenRouter** and **Z.ai** as draft/unverified templates pending credentials and TOS verification (never fabricate live results). | Confirmed |
| **C11** | Provider registration lifecycle | `POST /admin/v1/providers` registers only a disabled provider from a known `openai_compatible` template and stores a validated snapshot copy; no models or keys are auto-created. Re-registration requires the provider to be disabled and replaces the snapshot copy. M7 exposes enable/disable only (no provider delete). A health-check pass is process-local and authorizes enabling a currently-disabled provider; already-enabled providers stay enabled without a retroactive check. | Confirmed |

> **Review note:** C1–C5 and C7–C11 were confirmed during the Batch 0 design
> review on 2026-12-22; C6 remains recorded per `ROADMAP.md` M7 and #41. The
> provider registration/lifecycle decisions in § 5.1 were also confirmed during
> that review.

## Requirements

### 1. Admin API as sole management boundary

Every Web UI screen and interactive control consumes `/admin/v1/*` (`ROADMAP.md`
§9, ADR-0018). The UI must not duplicate administrative validation, optimistic
concurrency (`If-Match` / `expected_revision`), capability provenance checks,
audit recording, quota calculations, or routing scoring logic. Every mutation
from the UI produces the same audit events and `409` stale-revision behavior as
direct API calls.

HTML routes under `/admin` serve only the content-free Jinja2 shell, static
screen skeletons, and static assets. They never read SQLite, call `AdminService`
or `StorageBackend`, proxy another API, or embed operational data. A browser
fetches every read, mutation, preview, decision query, analytics window, and
health-check call directly from `/admin/v1/*` with the bearer header and renders
the JSON response without reimplementing validation or scoring logic.

There are **no server-rendered data fragments**. `/admin/v1/*` returns JSON
exclusively (never HTML fragments), and `/admin/*` HTML paths return only the
content-free shell or static skeleton markup. Vendored HTMX may assist the shell
(attaching the bearer header via `htmx:configRequest` where used), but every
operational request targets `/admin/v1/*`; no HTML endpoint authenticates or
renders operational data on the server.

### 2. Web UI shell and browser authentication

- `GET /admin` (and `/admin/`) serves a minimal, content-free HTML shell
  containing only the static application chrome and bearer-token entry gate. No
  provider names, models, key metadata, quota figures, decisions, or statistics
  are embedded in unauthenticated HTML or in any static screen template/partial.
  Non-asset HTML navigation paths under `/admin` return the same content-free
  shell/skeleton; HTML markup itself is public and contains no secrets or data
  (including when the Admin API is unconfigured).
- After entering the Admin API bearer token, the browser stores it in
  `sessionStorage` only (never `localStorage`, cookies, URL query strings, or
  server-side session tables) and sends `Authorization: Bearer <token>` on every
  `/admin/v1/*` request.
- If any `/admin/v1/*` request returns `401`, the UI clears the in-session
  token, discards displayed operational data, and returns to the token gate with
  a safe message.
- An explicit "Sign out / Clear token" control clears `sessionStorage` and
  resets the view.
- Responses under `/admin` emit strict security headers including a
  Content-Security-Policy disallowing external script/style origins and inline
  script injection (`default-src 'self'`).
- `/` is not occupied by the dashboard shell; `/health` remains unauthenticated
  and separate from `/admin/v1/health`.
- Static assets (including pinned, vendored HTMX) are bundled inside the Python
  package and served from `/admin/static/*` with zero external requests.

### 3. Web UI screens

The dashboard provides responsive, single-operator views for:

1. **Overview & Analytics:** active/disabled providers, configured model count,
   live quota headroom meters (used/limit/remaining, window type, reset info,
   provenance badge), active cooldowns and context breakers, deployment revision,
   key-ring active version, and time-windowed request analytics (`1h`, `24h`,
   `7d`, `30d`: total requests, request rate, success/error outcome counts,
   average/percentile latency, and quota estimation error ratio).
2. **Key Management:** list key metadata per provider (`provider`, `alias`,
   `source`, `enabled`, `key_version_id`, `revision`), add key (write-only
   modal, cleared from DOM on submit), rotate secret, enable/disable, delete
   with revision confirmation and warning when removing an override restores an
   env key, and key-ring status / version-rotation trigger. Plaintext keys are
   never rendered, echoed, or stored in browser storage.
3. **Provider & Model Registry:** list/enable/disable providers, inspect
   compliance key-cap status, health-check pass state, and eligibility status,
   view candidate `ProviderTemplate` entries, register or re-register a
   registered OpenAI-compatible provider from a template snapshot (provider only,
   disabled by default; no keys or models auto-created), run the provider health
   check tool, and create/edit/delete model overrides including capability values
   and mandatory provenance/source fields. Re-registration is allowed only while
   the provider is disabled. M7 exposes no provider-delete action. Enabling a
   provider that is not already enabled requires a passing health-check record in
   the current process; the UI explains the requirement, shows last-check status,
   and links to the health-check panel instead of silently enabling it.
4. **Quotas & Cooldowns:** inspect and edit global quota policy
   (`estimation_safety_margin`, `output_token_assumption`), per-model quota
   dimensions (including optional `reset_timezone` and `reset_time_of_day`),
   global `max_cooldown_seconds`, per-model `cooldown_seconds`, and manually
   clear an active cooldown.
5. **Routing Policy Editor:** inspect and edit routing weights (`quality`,
   `tool_support`, `latency`) and `latency_ceiling_ms`, edit per-model
   `fallback_models`, and run an interactive **Simulated Ranking Preview**
   backed by `POST /admin/v1/routing/preview` using optional proposed `weights`,
   `latency_ceiling_ms`, and a nested hypothetical `requirements` object
   (`input_tokens`, `reserved_output`, `requires_streaming`, `requires_tools`,
   `requires_vision`, `requires_json_schema`). Displays configured and
   normalized effective weights, ranked candidate scores with per-dimension
   contributions, observed telemetry inputs, and excluded models with rejection
   reasons.
6. **Explainable Routing Decision Explorer:** search and paginate past `free`
   routing decisions filtered by `request_id`, selected `model`, `provider`,
   `outcome`, and UTC time range (`since` / `until`). A row is a `free` decision
   when its persisted `decision` snapshot is non-null (`model` filters match the
   selected model from `decision.selected`, not the literal `free` virtual name
   or the provider-native `model_id`). Clicking a decision displays the selected
   model, effective weights, ranked candidates with normalized components and
   weighted contributions, observed reliability/latency metadata, and every
   excluded model with its reason code and detail. Older M5/M6 observations
   missing newly added fields render cleanly with an explicit "not recorded in
   earlier schema" indicator, and legacy rows with `request_id = NULL` are
   returned only when no `request_id` filter is applied.
7. **Audit Log:** read-only filtered view of append-only admin/security audit
   events (`resource_type`, `resource_id`, `actor`, `action`, `outcome`,
   `since`, `until`) plus an explicit retention-prune control showing pruned
   count and configured retention window.

### 4. Routing decision explorer and analytics API extensions

- Add nullable `request_id` to `telemetry_observations` (Alembic revision
  `0006`) so recorded requests can be searched by the request id returned to
  clients and emitted in structured logs. Request IDs accepted from an incoming
  `X-Request-ID` header must be 1–128 characters from the safe visible set
  `[A-Za-z0-9._:-]`; any missing, overlong, or non-conforming header value is
  replaced for logging, response headers, and persistence with a generated
  32-hex UUID id. Thus stored `request_id` values are bounded to 128 characters
  and the returned `X-Request-ID` always matches the stored value.
- Enrich the metadata-only `DecisionSnapshot` recorded for `model = free`
  observations to include:
  - `requested` (`"free"`), `selected`, `score`;
  - `weights` (effective configured policy values);
  - `contributions` (selected model's weighted contributions);
  - `estimates` (enabled flag and estimator policy metadata);
  - `candidates` (ranked list with `model`, `score`, `components`,
    `contributions`, and `observed` metadata: `reliability`, `multiplier`,
    `latency_ms`, `latency_source`, `samples`, `latency_samples`);
  - `excluded` (list of `{model, reason, detail}` explaining why each
    non-selected model was filtered out).
- Persist **no** prompt text, system instructions, tool declarations, completion
  content, or credentials in `telemetry_observations` or decision endpoints.
- `GET /admin/v1/decisions` lists only observations whose persisted `decision`
  snapshot is non-null (legacy M5/M6 `free` rows qualify; explicit-model rows do
  not). Query parameters:
  - `request_id`: exact match; 1–128 characters from `[A-Za-z0-9._:-]`
    (otherwise `422`); legacy rows with `request_id = NULL` never match it;
  - `model`: exact match on the selected router model id from
    `decision.selected` (not the provider-native `model_id`, and not the literal
    `free` virtual name);
  - `provider`: exact match on `observations.provider`;
  - `outcome`: validated `Outcome` enum value;
  - `since` / `until`: timezone-aware ISO 8601 timestamps (naive timestamps or
    `since > until` return `422`), filtering `since <= created_at < until`;
  - `limit`: `1–200`, default `50`; `offset`: `>= 0`, default `0`.
  Results are ordered newest-first by `created_at DESC, id DESC` and returned as
  `{items, total, limit, offset, next_offset}` where each summary item contains
  `id`, `request_id`, `created_at`, `provider`, `model_id`, `outcome`,
  `http_status`, `latency_ms`, `ttfb_ms`, `reserved_tokens`, `actual_tokens`,
  `selected`, `score`, `excluded_count`, and `legacy` (`true` when the persisted
  snapshot lacks newer fields; `excluded_count` is `null` for legacy rows).
- `GET /admin/v1/decisions/{id}` returns the full metadata-only detail for a
  decision observation: all summary fields plus `tool_requested`, `tool_valid`,
  `structured_requested`, `structured_valid`, and a normalized `decision`
  object. New rows expose `requested`, `selected`, `score`, `weights`,
  `contributions`, `estimates`, `candidates`, and `excluded`. Missing fields on
  legacy M5/M6 rows are returned as `null` (including `contributions`,
  `estimates`, `excluded`, and `requested`); absent `excluded` is `null` rather
  than an invented empty list. Malformed or non-object legacy `decision` JSON is
  surfaced as `decision: null` with `legacy: true` rather than failing the
  request. Unknown ids and observations with `decision = NULL` return `404`
  `decision_not_found`.
- Both decision endpoints require admin bearer auth and return no prompt,
  completion, tool-declaration, or credential content.
- Extend `GET /admin/v1/stats` (with optional `window` query parameter:
  `1h`, `24h`, `7d`, `30d`, or `all`, defaulting to `all` for backward
  compatibility with M6 callers) to return time-windowed request counts,
  requests/minute rate, outcome counts, latency summary (avg, and p50/p95 when
  observations exist), and reservation-vs-actual token error summary. Empty
  history yields zeros/`null` percentages and percentiles without division errors.
- `POST /admin/v1/routing/preview` has this strict JSON request schema
  (`extra="forbid"`):
  - `weights`: optional complete `RoutingWeights` object (`quality`,
    `tool_support`, `latency`; defaults to the current policy when omitted;
    rejected with `422` when total weight is not positive or forbidden keys are
    present);
  - `latency_ceiling_ms`: optional positive integer (defaults to the current
    policy value when omitted);
  - `requirements`: optional object with `input_tokens` (`>= 0`, default `0`),
    `reserved_output` (`>= 0`, default current `quota.output_token_assumption`),
    `requires_tools`, `requires_vision`, `requires_json_schema`, and
    `requires_streaming` (all boolean, default `false`). Unknown fields are
    rejected with `422`.
  It executes the real `core/routing.py` `select_model` logic against a
  read-only overlay carrying the proposed weights/ceiling and the current
  snapshot, telemetry estimates, and read-only capacity eligibility (quota
  availability, cooldown, breaker, and enabled-provider state). It never
  reserves or reconciles quota, mutates config/revision/audit state, or calls a
  provider. The `200` response schema is:
  `{revision, routing_enabled, weights, normalized_weights,
  latency_ceiling_ms, requirements, selected, score, contributions, estimates,
  candidates, excluded}` where `normalized_weights` sums to `1.0`, summaries use
  the `RankedCandidate` and `Exclusion` shapes recorded in `DecisionSnapshot`,
  and `requirements` echoes the fully resolved six-field object. When no model
  survives (for example all models excluded by hypothetical requirements), the
  response is still `200` with `selected: null`, `score: null`,
  `contributions: null`, `candidates: []`, and `excluded` populated. If routing
  is not configured, return `422` `routing_not_configured`.

### 5. Declarative `ProviderTemplate` and `OpenAICompatibleAdapter`

- Define a strict, frozen Pydantic `ProviderTemplate` schema (`extra="forbid"`)
  supporting two protocol kinds:
  - `openai_compatible`: onboardable via configuration alone using the generic
    `OpenAICompatibleAdapter`.
  - `custom`: metadata/defaults reference paired with a registered Python
    `ProviderAdapter` subclass (e.g., `google`, `mistral`). A custom template
    must name an existing custom adapter and is reference metadata only; it is
    not registrable through the template-registration endpoint.
- Required/allowed fields for an `openai_compatible` template:
  - `name` (lowercase identifier `^[a-z][a-z0-9_]*$`, unique across catalog
    templates; an `openai_compatible` template cannot shadow a registered custom
    adapter);
  - `display_name`;
  - `protocol: "openai_compatible"`;
  - `base_url` (validated `https://` URL; `http://` disallowed except explicit
    test/loopback opt-in);
  - `chat_path` (default `"/v1/chat/completions"`);
  - `models_path` (optional, e.g., `"/v1/models"`, for optional discovery in the
    health check/onboarding helper);
  - `auth_scheme` (closed enum, initially `bearer`);
  - `extra_headers` (optional mapping restricted to an explicit non-secret
    allowlist, e.g., attribution headers such as `HTTP-Referer`, `X-Title`);
  - `quirks` (closed strict sub-model with documented flags only, e.g.,
    `include_usage_in_stream`, `max_temperature`, `supports_system_role`,
    `error_envelope_variant`, `retry_after_header`);
  - `compliance` (documented metadata: `tos_url`, `tos_reviewed_at`,
    `pooling_policy`: `"unknown" | "prohibited" | "permitted"`,
    `min_request_interval_ms`: non-negative pacing floor request, `notes`);
  - `default_capabilities` (`Capabilities | None`) and `default_quota`
    (`list[QuotaDimension]`): optional starter prefill carrying mandatory
    provenance; never active until an operator creates a model;
  - `suggested_models` (`list[SuggestedModel]`, default empty): optional
    non-active model catalog hints;
  - `status`: `"draft" | "validated" | "active"` (shipping templates default to
    `"draft"` or `"validated"` — never auto-enabled in `config.yaml`).
- `SuggestedModel` is a strict, frozen, `extra="forbid"` model with:
  - `id: str` (non-empty provider-native model id; unique within a template);
  - `display_name: str | None = None`;
  - `capabilities: Capabilities | None = None` (when present uses capability
    provenance rules below);
  - `quota: list[QuotaDimension] = []`.
  Suggested models are advisory UI prefill only. Registration never creates
  `ModelConfig` records from them; the operator confirms/edits values and saves
  a model through the existing model endpoint.
- **Provenance terminology is enum-specific and must not be conflated:**
  - `Capabilities` values use `published | measured | assumed`.
    `published`/`measured` require a non-empty `source` naming the document and
    date or measurement; `assumed` forbids a `source`. Assumed capabilities
    never satisfy hard requirement filters.
  - `QuotaDimension` values use `published | measured | placeholder`.
    Unverified quota limits are `placeholder` (never labeled `assumed` in a
    quota object); the provider checklist records the source URL/date when
    promoting to `published`/`measured`.
  - Templates never promote `assumed` capability values or `placeholder` quota
    values to verified values without recorded evidence. Candidate templates
    that are not live-validated therefore use `assumed` capabilities and
    `placeholder` quotas.
- **Forbidden fields** in `ProviderTemplate`: any secret/key material, any
  environment-variable name override (ADR-0002 `<PROVIDER>_KEY_<ALIAS>` stays
  authoritative), and any key-cap override (`_KEY_CAPS` in code stays
  authoritative, defaulting unlisted providers to `2` per `CONSTITUTION.md` §6.1).
- `OpenAICompatibleAdapter` implements the full `ProviderAdapter` protocol
  (unary `chat_completion` and streaming `stream_chat_completion`) including:
  - OpenAI-style messages, `system` role, `tools`/`tool_choice`/`role: "tool"`,
    vision image parts, `response_format` (`json_object` / `json_schema`);
  - SSE streaming chunk translation with fail-fast post-stream semantics
    (`CONSTITUTION.md` §5.3);
  - standardized error classification (`429` + `Retry-After`, `401`/`403` auth,
    `400` validation vs context-length detection, `5xx`, timeouts, malformed
    bodies).
- **Conservative-compliance pacing is mandatory and code-enforced.** Every
  template provider is routed through a shared in-memory per-provider pacer
  (monotonic timestamps + async lock owned by the runtime snapshot/dispatcher,
  not per-request adapter instances) before each dispatched attempt (including
  retries and health-check probes). For a provider with `pooling_policy` equal
  to `"unknown"` or `"prohibited"`, Conservative Compliance Mode applies and the
  effective minimum interval is
  `max(template.compliance.min_request_interval_ms, CONSERVATIVE_MIN_REQUEST_INTERVAL_MS)`,
  where `CONSERVATIVE_MIN_REQUEST_INTERVAL_MS` is a non-zero code constant (1,000
  ms in M7) that templates cannot lower. Omitting `pooling_policy` defaults to
  `"unknown"`, so an unreviewed template can never disable pacing by declaring
  `min_request_interval_ms: 0`. Only an explicitly reviewed `"permitted"`
  provider may run without mandatory pacing (and still honors a configured
  positive interval). This resolves the M1 note in ADR-0003: existing
  `google`/`mistral` adapters keep their reviewed behavior unchanged, while all
  M7 template providers receive guaranteed pacing in conservative mode. Pacing
  never sleeps while holding the quota lock or blocks other providers.

#### 5.1 Provider template catalog and registration lifecycle

- **Catalog vs registered provider.** Packaged templates under
  `src/free_router/providers/template_definitions/*.yaml` (plus optional
  `ROUTER_TEMPLATES_DIR`) form a read-only discovery catalog. A catalog entry
  alone is not a supported provider, cannot route traffic, and does not appear
  in `supported_providers()`. Custom Python adapters (`google`, `mistral`)
  remain supported directly.
- **Registration endpoint.** `POST /admin/v1/providers` accepts a strict body
  `{"template": "<name>", "expected_revision": <int>}` (revision may also arrive
  via `If-Match`; missing/mismatched revision follows M6 `422`/`409`
  conventions). It loads and strictly validates the named catalog template,
  rejects unknown templates with `404` `template_not_found`, rejects
  `protocol: "custom"` templates with `422` `template_not_registrable`, and
  rejects built-in/custom provider collisions with `409` `provider_exists`.
- **What registration creates.** Registration persists only a registered
  provider definition and an enabled=false provider policy in one audited,
  revision-guarded transaction: a `managed_configs` record with
  `resource_type = "provider_template"`, `resource_key = <provider name>`, and
  the full validated template JSON as a **snapshot copy**. It creates no keys
  and no model records. The response is the provider detail view (including the
  new revision, `enabled: false`, template metadata, and empty health-check
  state). The audit event uses action `provider.register` (or
  `provider.reregister`) with no secret material.
- **Snapshot stability and re-registration.** Later edits to the catalog
  template file do not affect an already registered provider; the stored
  snapshot copy is used at snapshot build and after restart. Re-registering an
  existing template provider is allowed only while it is disabled; if currently
  enabled the call returns `409` `provider_enabled` until the operator disables
  it. Re-registration atomically replaces the snapshot copy, keeps the provider
  disabled, clears any process-local health-check pass for it, and records
  `provider.reregister`.
- **Runtime resolution.** When building a runtime snapshot, the effective
  provider registry is built-in custom adapters plus managed `provider_template`
  snapshots. `supported_providers()` and `build_adapter()` resolve a registered
  `openai_compatible` provider to `OpenAICompatibleAdapter` constructed with its
  snapshot template; catalog entries that were never registered do not resolve,
  and `build_effective_config` accepts a model only when `model.provider` is in
  that registry.
- **Lifecycle operations.** M7 exposes enable/disable through the existing
  `PUT /admin/v1/providers/{provider}` and has **no provider delete endpoint**.
  Disabling blocks routing while preserving the registration snapshot, encrypted
  keys, and model overrides across restart. Managed model overrides remain
  deletable via `DELETE /admin/v1/models/{model_id:path}`. The operator sequence
  is: register provider (disabled) → add credential through existing key
  endpoints or env var → add model override (UI may prefill from template
  defaults/suggested models) → run health check → enable provider after a
  passing check (see §8). Onboarding a new provider via template **never**
  enables it in active routing automatically.

### 6. Config-driven wall-clock quota resets

- Extend `QuotaDimension` (`src/free_router/quota/dimensions.py`) with two
  optional fields permitted only when `reset == WindowReset.FIXED` **and**
  `window_seconds == 86400` (daily wall-clock reset):
  - `reset_timezone: str | None = None` (validated IANA timezone name via
    stdlib `zoneinfo.ZoneInfo`, e.g., `"UTC"`, `"America/Los_Angeles"`);
  - `reset_time_of_day: str | None = None` (24-hour `"HH:MM"`, validated;
    requires `reset_timezone`; defaults to `"00:00"` when `reset_timezone` is
    set). Supplying `reset_time_of_day` without `reset_timezone` is rejected.
- Reject `reset_timezone` or `reset_time_of_day` on `WindowReset.ROLLING`
  dimensions, and reject wall-clock fields on a `FIXED` window whose
  `window_seconds != 86400`, with clear validation errors (`422` via Admin API).
- Pure boundary helpers compute the current local bucket `[start, end)` and the
  next wall-clock reset instant in the configured timezone using
  `zoneinfo.ZoneInfo` and calendar dates, converting UTC instants with offsets
  for that date. A spring-forward local day has a 23-hour span and a fall-back
  local day a 25-hour span; both yield exact local boundary instants (not
  `now + 24h`). Nonexistent local target times advance to the first valid local
  instant and ambiguous target times use the first occurrence deterministically.
- Live tracking in `quota/tracker.py` uses the wall-clock bucket for **all**
  fixed-window operations when the fields are set: `used(now)`, `has_room(now,
  additional)`, `bucket_of`/`bucket_end`, `snapshot_usage()`, `available()`,
  and `daily_requests_exhausted()`. Entries record the wall-clock instant at
  reservation/reconciliation (while monotonic timestamps continue to drive
  rolling windows and spacing semantics). `_Window.prune()` retains entries
  whose wall timestamp is at or after the current wall-clock bucket start, so a
  25-hour fall-back day never loses earlier usage inside the live bucket.
  Reconfiguring a dimension with different timezone/time-of-day fields starts a
  new window identity instead of reusing entries under different boundaries.
- Persist and restore the computed UTC `reset_at` boundary and wall-clock entry
  timestamps identically through the existing `quota_windows` table with **no
  schema change**. `export_windows()` writes `reset_at` as the computed UTC
  ISO boundary for wall-clock dimensions; `import_windows()` derives the
  dimension from current configuration, discards usage outside the current
  wall-clock bucket, and matches `reset_at` against the current computed
  boundary. Restarting before a boundary preserves live usage; starting after
  the boundary restores an empty bucket.
- Add the `tzdata` package as a runtime dependency (and lock it in `uv.lock`)
  so IANA timezone data is guaranteed inside `python:3.13-slim`, which may ship
  without system zoneinfo files. Container verification loads
  `America/Los_Angeles` explicitly.
- When neither field is set on a `FIXED` window, preserve the existing
  documented monotonic-epoch behavior for backward compatibility.
- No code-driven quota/reset plugin interface is introduced.

### 7. Provider eligibility checklist and conservative compliance

Before any provider is enabled for pooled-key routing (`ROADMAP.md` §2,
Principle 8; `CONSTITUTION.md` §6.1), a written checklist must document:

1. supported free-tier models;
2. request and token limits relevant to routing (with provenance and source URL
   or measurement date);
3. reset and cooldown behavior (`rolling` vs `fixed` wall-clock timezone,
   `Retry-After` headers);
4. supported request capabilities (context window, structured output, vision);
5. streaming support;
6. tool/function-calling support;
7. provider-specific request/response differences and quirk flags;
8. provider terms / rules around API-key pooling and automated usage, mapping to
   either explicit permission (reviewed `_KEY_CAPS` code change) or
   conservative compliance mode (default max `2` keys + mandatory code-enforced
   request pacing as specified in § 5).

The checklist lives alongside the provider template documentation so every
candidate provider carries an auditable record. Omitted `pooling_policy`
defaults to `"unknown"` and therefore enforces both the `2`-key cap and the
non-zero conservative pacing floor; pacing cannot be disabled by a template for
an unknown or prohibited provider.

### 8. Provider health check runner and enablement gate

- Provide a reusable health check runner reachable via
  `POST /admin/v1/providers/{provider}/health-check` (and a button/panel in the
  Web UI), accepting a strict JSON body (`extra="forbid"`):
  - `model_id: str | null = null` — required whenever any completion, streaming,
    or tool probe is enabled; must name a configured model whose provider matches
    `{provider}` (unknown `model_id` or wrong provider returns `404`/`422`);
  - `key_alias: str | null = null` — defaults to the selected model's first
    enabled key alias; unknown alias returns `404`;
  - `check_models_list: bool = false`;
  - `check_completion: bool = true`;
  - `check_streaming: bool = false`;
  - `check_tools: bool = false`;
  - `bypass_cooldown: bool = false` — the **only** bypass flag; it allows probes
    to run despite an active cooldown for the target provider/model. It never
    bypasses missing credentials, `_KEY_CAPS`, template validation, strict-$0
    free-tier restrictions, or conservative-compliance pacing.
- Ordered check stages (stopping or marking dependent checks `skipped` on
  earlier failure):
  1. `template_valid` — schema and base URL validation (0 quota cost);
  2. `credentials_present` — checks key resolution without returning or logging
     secret material (0 quota cost);
  3. `connectivity_models_list` — optional `GET {models_path}` if declared and
     requested (typically 0 completion-token cost);
  4. `unary_completion` — minimal single-token/short prompt completion verifying
     auth, payload translation, latency, and response parsing (explicit minimal
     quota cost);
  5. `streaming` — optional minimal streamed completion verifying SSE chunks and
     finish reason (explicit minimal quota cost);
  6. `tool_calling` — optional minimal single-tool call verifying tool request
     and response translation (explicit minimal quota cost).
- Returns a structured, secret-free report: `provider`, `model_id`, `key_alias`,
  `checked_at`, `overall_status` (`pass | fail | warn`), per-stage objects
  `{status: pass|fail|warn|skipped, latency_ms, error_category,
  retry_after_seconds}` in stage order, whether the provider spent free-tier
  quota during the check, and `gating_eligible`. Error categories are safe labels
  and never raw keys or full provider error dumps containing echoed tokens.
- **Overall status semantics:** `fail` if any executed stage fails; `warn` if no
  stage failed but the run cannot authorize enablement (for example completion
  probes were not requested, `model_id` was absent, or an active cooldown caused
  required completion stages to be `skipped` without `bypass_cooldown`); `pass`
  only when `template_valid`, `credentials_present`, and `unary_completion` all
  executed and passed and every other requested stage passed. `gating_eligible`
  is true exactly when `overall_status == "pass"`.
- **Safety rules:**
  - Never runs automatically at startup or during `/health` liveness probes.
  - Enforces strict $0: runs only against configured free-tier endpoints, and
    respects active cooldowns unless `bypass_cooldown: true` is explicitly sent
    by the operator. Probes use the same provider pacing and adapter code path
    as real traffic (no pacing bypass).
  - Never enables a provider automatically. The latest report summary is kept
    in memory on `app.state` (not persisted) and surfaced by the UI; it is lost
    on restart.
- **Enablement gate (process-local):** `PUT /admin/v1/providers/{provider}` with
  `enabled: true` is permitted only when:
  - the provider is already enabled in the current effective snapshot (this
    preserves M6/config-enabled providers without a retroactive check), or
  - the current process holds a passing (`gating_eligible`) health-check record
    for that provider matching its provider definition identity at check time
    (the registered template snapshot digest for template providers, or the
    stable built-in adapter identity for `google`/`mistral`) and the provider's
    key-metadata state at check time.
  A provider that is disabled (including a newly template-registered provider,
  which always starts disabled) must pass a health check in the current process
  before its first enablement or re-enablement. A pass is invalidated by process
  restart, template re-registration, or any create/rotate/status/delete mutation
  of that provider's keys; it stays valid across disable→enable within the same
  process unless one of those invalidations occurs. There is no API flag to
  bypass the gate. A blocked enable returns `409` with code
  `health_check_required`, is audited as a rejected `provider.update`, and the
  UI shows the requirement plus a link to run the health check. Enabling still
  requires `expected_revision`/`If-Match` optimistic concurrency.

### 9. Pre-configured candidate templates and validation status

- Ship declarative `ProviderTemplate` definitions (disabled by default, outside
  active `config.yaml`) for all five roadmap candidate providers:
  - **Groq** (`openai_compatible`)
  - **Cerebras** (`openai_compatible`)
  - **SambaNova** (`openai_compatible`)
  - **OpenRouter** (`openai_compatible`)
  - **Z.ai** (`openai_compatible`, subject to contract verification during
    implementation; switch to `custom` if wire format diverges from OpenAI chat
    completions)
- Per **C10** (matching #33 acceptance criteria):
  - **Groq, Cerebras, and SambaNova** must be live-validated against real free
    tiers during Batch 4 (operator-run, recorded with date, model IDs, observed
    limits/headers, streaming/tool outcomes, and TOS checklist — **never** run
    in CI or automated tests).
  - **OpenRouter and Z.ai** ship as `draft` templates with `assumed` capability
    provenance and `placeholder` quota provenance until credentials and TOS
    evaluations are supplied.
- Honest provenance uses the exact enum vocabularies defined in § 5:
  capabilities are `assumed` until `published`/`measured` with a recorded
  `source`; quota limits are `placeholder` until `published`/`measured` with
  documented evidence. Any fact that cannot be confirmed from current official
  provider documentation uses those unverified markers rather than being
  guessed.

### 10. Optional guided provider onboarding target workflow

Document the long-term guided workflow (`ROADMAP.md` M7) cleanly in the
developer/operator docs:

```text
Select template (or enter custom OpenAI-compatible base URL)
   ↓
Enter credentials (encrypted via Admin API or env var)
   ↓
Discover available models (optional GET /models where provider supports it)
   ↓
Load / confirm capabilities and provenance (operator confirms — never auto-verified)
   ↓
Load / confirm free-tier quota limits and reset schedule (operator confirms)
   ↓
Review TOS / eligibility checklist (operator confirms)
   ↓
Run provider health check runner
   ↓
Explicitly enable provider / model(s)
```

In M7, template selection, provider registration (disabled snapshot), credential
entry, adding confirmed model overrides, optional model discovery (when
`models_path` is declared), health check execution, and explicit enablement
(after a passing health check) are supported; automatic scraping of provider
docs/TOS/quotas is explicitly out of scope.

## Behavioral Rules

1. **No parallel UI logic:** all validation, ranking previews, revision checks,
   quota accounting, and health checks execute on the server via `/admin/v1/*`.
2. **Strict $0 spend:** templates, health checks, and onboarding never configure
   or fall back to paid endpoints.
3. **Credential-free defaults & hermetic CI:** shipping candidate templates does
   not add required env vars to `config.yaml`, `ci.yml`, or `docker-compose.yml`
   until an operator explicitly enables a model. `make test-hermetic` stays
   green with zero provider credentials set.
4. **Honest provenance:** capability provenance uses `assumed` (and
   `published`/`measured` require a recorded `source`); quota provenance uses
   `placeholder` (and `published`/`measured` require documented evidence).
   Templates never promote unverified values to verified ones without that
   recorded source URL/date or actual measurement.
5. **Conservative compliance default:** any newly onboarded provider without a
   reviewed `_KEY_CAPS` entry in code is capped at `2` keys, defaults to
   `pooling_policy: unknown`, and receives mandatory code-enforced request pacing
   (at least `CONSERVATIVE_MIN_REQUEST_INTERVAL_MS`) that its template cannot
   lower.
6. **Optimistic concurrency in UI:** every UI mutation sends the current
   deployment `revision` in `If-Match` / `expected_revision` and renders a clear
   conflict banner on `409` prompting the user to reload rather than silently
   overwriting.
7. **Privacy parity:** decision explorer, analytics, health check reports, and
   UI HTML never expose prompt text, system instructions, tool declarations,
   completion text, plaintext API keys, ciphertext, or master key ring material.
8. **Backward compatibility:** existing M0–M6 API contracts, routing behavior,
   quota tracking, telemetry recording, and explicit-model rules remain intact.

## Acceptance Scenarios

### Scenario 1: Content-free dashboard shell exposes no data

- **Given** the router is running with an Admin API bearer token configured
- **When** a browser requests `GET /admin` or any other non-asset `/admin/*`
  HTML route, authenticated or not
- **Then** the response returns `200` with only content-free shell/skeleton
  markup that never read SQLite or call `AdminService`/`StorageBackend`
- **And** the HTML contains no provider names, model IDs, key aliases, quota
  values, decisions, or statistics
- **And** `/admin/v1/*` returns JSON only and every `/admin/v1/*` call without a
  valid bearer token returns `401`.

### Scenario 2: Browser bearer auth and 401 sign-out reset

- **Given** the operator enters a valid Admin bearer token in `/admin`
- **When** the dashboard loads Overview and Key Management screens
- **Then** requests send `Authorization: Bearer <token>` and the token is stored
  only in `sessionStorage` (not `localStorage` or cookies)
- **And** if a subsequent `/admin/v1/*` call returns `401` (or the operator
  clicks Sign out), `sessionStorage` is cleared and the UI returns to the token
  gate with no stale data displayed.

### Scenario 3: End-to-end key management without leaking secrets

- **Given** the operator is signed in to `/admin`
- **When** the operator adds a provider key, rotates its secret, disables it,
  and views the key list
- **Then** all operations call `/admin/v1/providers/{provider}/keys*` with
  `expected_revision` / `If-Match`
- **And** plaintext key material is cleared from the form after submission and
  never appears in any DOM view, API response, audit event, or log.

### Scenario 4: Optimistic concurrency conflict handled cleanly in UI

- **Given** the Policy Editor loaded revision `5`
- **When** another client advances the deployment revision to `6` and the
  operator submits updated routing weights from the UI
- **Then** `/admin/v1/routing/weights` returns `409`
- **And** the UI shows a conflict message with a refresh action and does not
  silently overwrite revision `6`.

### Scenario 5: Server-side simulated ranking preview matches real routing

- **Given** multiple eligible models with routing priors and telemetry
- **When** the operator adjusts weight sliders in the Policy Editor and clicks
  Preview (with `requirements` including hypothetical tool/context needs)
- **Then** the UI calls `POST /admin/v1/routing/preview` with the strict nested
  `requirements` schema
- **And** the returned normalized weights and ranked scores, contributions, and
  exclusions match `core/routing.py` for the same inputs
- **And** live weights, deployment revision, quota windows, and audit logs are
  unchanged
- **And** a hypothetical requirement set that excludes every model returns `200`
  with `selected: null` and populated `excluded`.

### Scenario 6: Routing Decision Explorer search and breakdown

- **Given** several `model = free` requests have completed with telemetry enabled
- **When** the operator searches `/admin/v1/decisions` (or the Decision Explorer
  UI) by `request_id`, selected model, provider, outcome, or UTC time range
- **Then** only non-null `free` decision rows match, ordered newest-first by
  `created_at DESC, id DESC` with pagination metadata
- **And** inspecting one decision displays selected model, effective weights,
  ranked candidates with components/contributions/observed inputs, and excluded
  models with rejection reasons
- **And** invalid/overlong `request_id` filters (`> 128` chars), naive
  timestamps, or `since > until` return `422`
- **And** no prompt or completion content appears anywhere in the response.

### Scenario 7: Backward compatibility for older decision records

- **Given** `telemetry_observations` contains M5/M6 rows with `request_id = NULL`
  and legacy `decision` JSON lacking `contributions` or `excluded`
- **When** the operator lists and opens those rows in the Decision Explorer
- **Then** the API and UI succeed without error, `legacy` is true, missing
  `contributions`/`estimates`/`excluded`/`requested` fields return `null`, and
  the UI clearly indicates fields not recorded under the earlier schema
- **And** applying a `request_id` filter excludes those `NULL` legacy rows.

### Scenario 8: Focused single-user analytics windows

- **Given** telemetry observations span the last 30 days
- **When** the operator selects `1h`, `24h`, `7d`, or `30d` in Overview /
  `GET /admin/v1/stats?window=...`
- **Then** request counts, request rate, outcome breakdown, latency summary, and
  token estimation error ratios reflect only observations within that window
- **And** omitting `window` preserves M6's existing response fields.

### Scenario 9: Config-only onboarding of an OpenAI-compatible provider

- **Given** a valid `openai_compatible` `ProviderTemplate` for a new provider
  (tested with a synthetic provider and fake HTTP transport)
- **When** `POST /admin/v1/providers` registers the template, a credential is
  supplied, and a model is configured
- **Then** registration returns the new provider disabled with no auto-created
  keys or models, and `GET /admin/v1/provider-templates` exposes the catalog
- **And** `supported_providers()` and `build_adapter()` resolve the registered
  provider to `OpenAICompatibleAdapter` with zero new Python adapter code and
  zero edits to `core/routing.py`
- **And** unary, streaming, tool-calling, vision, structured-output, and error
  classification all pass through the generic adapter.

### Scenario 10: Compliance invariants enforced on templates

- **Given** a `ProviderTemplate` attempts to include a secret field (`api_key`),
  an env-var override, or a `key_cap` override
- **When** the template is validated
- **Then** validation fails with a clear error
- **And** a valid template for an unlisted provider still receives the
  code-enforced key cap of `2` (`CONSTITUTION.md` §6.1)
- **And** an unknown/prohibited `pooling_policy` provider with
  `min_request_interval_ms: 0` still enforces the non-zero
  `CONSERVATIVE_MIN_REQUEST_INTERVAL_MS` pacing floor, while an explicitly
  reviewed `permitted` provider with no interval is not artificially delayed.

### Scenario 11: Wall-clock quota reset across DST boundary

- **Given** a `QuotaDimension` configured with `reset: fixed`,
  `window_seconds: 86400`, `reset_timezone: "America/Los_Angeles"`, and
  `reset_time_of_day: "00:00"`
- **When** usage is recorded before midnight Pacific on a DST spring-forward
  (23-hour local day) or fall-back (25-hour local day) day and `used()` /
  `has_room()` observe time advancing past midnight Pacific
- **Then** the bucket resets at exact local midnight Pacific (not 24 hours from
  the previous timestamp and not process boot epoch)
- **And** during the 25-hour fall-back day, `used()`, `has_room()`, and
  `prune()` retain all entries in the live local-day bucket (nothing from the
  first hour is dropped by a 24-hour lookback)
- **And** restarting the router before midnight preserves the persisted UTC
  `reset_at` boundary and live bucket usage; restarting after the boundary
  restores an empty bucket
- **And** the container image resolves `America/Los_Angeles` via the bundled
  `tzdata` package with no system-zoneinfo dependency.

### Scenario 12: Health check runner validates provider and gates enablement

- **Given** a newly template-registered OpenAI-compatible provider (disabled)
  with configured model and credential
- **When** the operator triggers `POST /admin/v1/providers/{provider}/health-check`
  with auth, unary, streaming, and tools checks enabled
- **Then** each stage executes in order, reports `pass | fail | warn | skipped`,
  latency, safe error category, and `gating_eligible` without leaking secrets
- **And** if auth fails, downstream completion/streaming/tool checks are marked
  `skipped` and `overall_status` is `fail`
- **And** the provider is not automatically enabled on pass
- **And** enabling before a pass returns `409 health_check_required` (audited as
  rejected), while enabling after a `gating_eligible` pass succeeds
- **And** a provider already enabled by M6 config stays enabled without a
  retroactive check, and a process restart clears a prior pass so a disabled
  provider must be re-checked before re-enablement.

### Scenario 13: Candidate templates ship disabled and hermetic CI stays green

- **Given** pre-configured templates exist for Groq, Cerebras, SambaNova,
  OpenRouter, and Z.ai
- **When** the router starts with default `config.yaml` and no new provider
  credentials set, and `make test-hermetic` runs
- **Then** startup succeeds and all tests pass without contacting any external
  provider or requiring Groq/Cerebras/SambaNova/OpenRouter/Z.ai credentials.

### Scenario 14: Single-container deployment without Node or CDNs

- **Given** the container image is built with `make docker`
- **When** the container runs as non-root (`10001:10001`) in a network-isolated
  environment for the browser
- **Then** `Dockerfile` contains no Node.js stage, `/health` returns `200`, and
  `/admin` loads all HTML, CSS, JS, and HTMX assets from local static routes
  with zero external requests.

### Scenario 15: Registered provider snapshot and lifecycle

- **Given** a registered OpenAI-compatible provider created via
  `POST /admin/v1/providers` from a catalog template
- **When** the operator manages the registration, catalog, and lifecycle over
  restarts
- **Then** it starts disabled, creates no model/key records, and stores a
  snapshot copy in `managed_configs` (`provider_template`)
- **And** editing the catalog template file does not alter the registered
  provider until an explicit re-registration while disabled; re-registering
  while enabled returns `409 provider_enabled`
- **And** disabling blocks routing without deleting keys, models, or the
  registration snapshot across restart
- **And** no provider delete endpoint exists in M7, while managed model
  overrides remain deletable through the existing model endpoint.

## Edge Cases

- **Unconfigured Admin API (`503 admin_unconfigured`):** `/admin` still serves
  the content-free shell; when `/admin/v1/*` returns `503 admin_unconfigured`,
  the UI renders a clear "Admin API is disabled / unconfigured" notice without
  crashing or exposing internal config.
- **No routing policy configured:** Policy Editor shows routing disabled state;
  `POST /admin/v1/routing/preview` returns `422` with code
  `routing_not_configured`.
- **All candidates excluded in preview:** returns `200` with `selected: null`
  and full `excluded` reasons instead of an error.
- **Enabling a disabled provider without a current-process health pass:** returns
  `409 health_check_required`; enabling an already-enabled M6 provider is
  unaffected.
- **Re-registering an enabled registered provider:** returns `409`
  `provider_enabled`; operator must disable first, re-register, re-check health,
  then enable.
- **Empty decision/telemetry history:** Decision Explorer and analytics render
  clean empty states (never divide-by-zero on rates or percentiles).
- **Template name collision:** an `openai_compatible` template cannot shadow a
  registered custom adapter (`google`, `mistral`) or duplicate another catalog
  template name; a `custom` template must name an existing custom adapter and is
  metadata-only (not registrable through `POST /admin/v1/providers`).
- **Non-HTTPS template `base_url`:** rejected by default (except explicit
  `127.0.0.1`/`localhost` test harness flag in tests).
- **Streaming health check failure mid-stream:** marks `streaming` stage `fail`
  with safe error category and terminates cleanly.
- **Provider returning `Retry-After` on health check `429`:** health check
  reports `warn`/`fail` with `rate_limit` category and the parsed `Retry-After`
  seconds without retrying aggressively.
- **Model id with slash (`google/gemini-3.5-flash-lite`):** UI URL-encodes path
  parameters consistently matching `/admin/v1/models/{model_id:path}` routes.

## Error Behavior

- All `/admin/v1/*` errors keep M6's JSON envelope (`{error: {code, message,
  request_id}}`).
- Status codes follow existing conventions: `401` missing/invalid bearer token,
  `404` unknown provider/model/template/decision/key alias (including
  `template_not_found` and `decision_not_found`), `409` stale revision,
  duplicate resource, health-gate refusal (`health_check_required`), or enabled
  re-registration/re-registration conflict (`provider_enabled`,
  `provider_exists`), `422` validation failure (including invalid template,
  custom-template registration, invalid IANA timezone, invalid `HH:MM`, invalid
  capability provenance, invalid `request_id` filter/time range, invalid preview
  weights/requirements, `routing_not_configured`), `503` admin unconfigured or
  storage unavailable.
- Health check upstream failures return `200` with a structured stage report
  (`overall_status: "fail"` or `"warn"` with `gating_eligible: false`) so the UI
  renders diagnostics cleanly, while invalid request/provider/model lookup
  returns `404`/`422`.
- No error body, HTML content, or log line includes API keys, master keys,
  provider response bodies, or prompt/completion text.

## Security / Privacy Considerations

- **Content-Security-Policy:** `/admin` sets `Content-Security-Policy:
  default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:;
  connect-src 'self'; frame-ancestors 'none'; base-uri 'none'`, plus
  `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`.
- **XSS safety:** Jinja2 autoescaping enabled globally for the static shell;
  decision/audit/error strings are rendered client-side with DOM text APIs
  (`textContent`/`createElement`), never with `|safe` or `innerHTML`. There are no
  server-rendered data fragments.
- **Request-ID hygiene:** stored/logged `request_id` values are bounded to 128
  characters from `[A-Za-z0-9._:-]`; non-conforming input is replaced with a
  generated UUID id so query strings and log lines cannot inject arbitrary text.
- **Secret handling:** key inputs use `type="password"` with
  `autocomplete="off"`, are cleared immediately on submit/cancel, and never
  stored in `sessionStorage` or `localStorage`.
- **Bearer token hygiene:** stored only in `sessionStorage`; never placed in
  URLs, query parameters, referrers, or server logs.
- **Network exposure:** loopback-by-default container publishing from M6 stays
  unchanged (`127.0.0.1:8000`).
- **Privacy invariant:** `telemetry_observations`, `/admin/v1/decisions`,
  `/admin/v1/stats`, and `/admin/v1/providers/*/health-check` remain strictly
  metadata-only (`CONSTITUTION.md` §9.1).

## Explicit Non-Goals

- Public multi-tenant SaaS access, billing, subscriptions, or signup UI.
- RBAC, SSO, multi-user accounts, or server-side session cookies.
- Custom fine-tuning model hosting or training workflows (`ROADMAP.md` §10).
- Image generation, audio APIs, or embeddings (`ROADMAP.md` §10).
- Guaranteed fully automatic zero-touch provider onboarding (`ROADMAP.md` M7).
- Arbitrary code-driven quota/reset plugins or a universal non-OpenAI HTTP DSL.
- Client-side JavaScript reimplementation of routing or validation logic.
- Server-rendered operational data fragments or HTML routes reading SQLite or
  calling `AdminService` directly.
- A provider-delete endpoint in M7; provider registrations persist for audit and
  restart while enable/disable controls routing.
- Node.js / npm build pipelines or external CDN runtime dependencies.
- Automatic enablement of candidate providers or automatic paid fallback.
- Decision-model advisory routing (that is M8, `specs/008-*` on
  `M8-Batch0-Design`).
