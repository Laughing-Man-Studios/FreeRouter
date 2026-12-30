# Implementation Plan: M7 Extensible Provider Platform & Web UI

**Feature ID:** `009-extensible-provider-platform`
**Companion documents:** `spec.md` (behavioral contract), `tasks.md` (batch
breakdown)
**Planning issue:** #41 (parent epic #31)
**Child issues:** #32 (Web UI), #33 (Provider Onboarding Framework & Templates)
**Design ADRs:** ADR-0018 (content-free Web UI shell at `/admin` consuming
Admin API), ADR-0019 (declarative `ProviderTemplate`, generic
`OpenAICompatibleAdapter`, config-driven quota resets)

## Technical Approach

Extend the existing single-process FastAPI + SQLite architecture cleanly without
adding Node.js, external databases, queues, or runtime CDN dependencies. Follow
strict dependency order:

1. **Admin API data extensions first** (Batch 1, `#32` backend prep): add
   bounded `request_id` + enriched `DecisionSnapshot` persistence, queryable
   decision explorer endpoints, time-windowed analytics rollups, and
   server-side `POST /admin/v1/routing/preview` with the strict request/response
   schema.
2. **Web UI consuming `/admin/v1/*`** (Batch 2, `#32`): build content-free
   Jinja2 shell/screen skeletons + vendored HTMX + minimal vanilla JS/CSS under
   `src/free_router/ui/`, mounted at `/admin` with strict CSP and
   `sessionStorage` bearer auth. HTML routes never read data or render
   operational fragments; all screens fetch `/admin/v1/*` JSON and render via
   safe DOM APIs.
3. **Provider platform core** (Batch 3, `#33` core): add config-driven
   wall-clock reset fields on `QuotaDimension` (with `tzdata` for slim images),
   declarative `ProviderTemplate` schema + catalog in
   `providers/template_definitions/`, generic `OpenAICompatibleAdapter`, shared
   provider pacing, dynamic adapter resolution in `providers/base.py`, and
   Admin API catalog/registration routes with managed snapshot copies.
4. **Health check runner, candidate templates, validation & docs** (Batch 4,
   `#33`): build the explicit staged health check runner (API + UI panel) with
   the process-local enablement gate, author candidate templates +
   TOS/eligibility checklists for Groq, Cerebras, SambaNova, OpenRouter, and
   Z.ai, execute and record manual live free-tier validation for
   Groq/Cerebras/SambaNova, and write the adapter developer guide.
5. **End-to-end verification & close-out** (Batch 5, `#31`): run `make check`,
   `make test-hermetic`, `make docker`, container smoke check (including `/admin`
   offline asset loading and `tzdata` timezone resolution), verify every
   acceptance scenario (Scenarios 1–15), and record the milestone report.

## UI Screen → Admin API Endpoint Mapping

Every UI screen maps directly to `/admin/v1/*`. Existing M6 endpoints are reused
as-is; new M7 endpoints are marked **(new)**.

| UI Screen (`/admin/...`) | Operations | Admin API Endpoint(s) |
| :--- | :--- | :--- |
| Auth Gate (`/admin`) | Verify entered token, sign out | `GET /admin/v1/status` *(validates token; clears `sessionStorage` on `401`)* |
| Overview & Analytics | Status, health, key-ring, quota gauges, cooldowns, request rates & window rollups | `GET /admin/v1/status`, `GET /admin/v1/health`, `GET /admin/v1/providers`, `GET /admin/v1/quotas`, `GET /admin/v1/cooldowns`, `GET /admin/v1/stats?window={1h\|24h\|7d\|30d\|all}` **(extended)** |
| Key Management | List metadata, add, rotate secret, enable/disable, delete, key-ring status/rotate | `GET /admin/v1/providers/{p}/keys`, `POST /admin/v1/providers/{p}/keys`, `PUT /admin/v1/providers/{p}/keys/{alias}`, `PATCH /admin/v1/providers/{p}/keys/{alias}`, `DELETE /admin/v1/providers/{p}/keys/{alias}`, `GET /admin/v1/key-ring`, `POST /admin/v1/key-ring/rotate` |
| Provider & Model Registry | List/toggle providers (enable gated by pass), inspect/register templates, run health check, CRUD models & capabilities | `GET /admin/v1/providers`, `GET /admin/v1/providers/{p}`, `PUT /admin/v1/providers/{p}`, `POST /admin/v1/providers` **(new)**, `GET /admin/v1/provider-templates` **(new)**, `GET /admin/v1/provider-templates/{name}` **(new)**, `POST /admin/v1/providers/{p}/health-check` **(new)**, `GET /admin/v1/models`, `GET /admin/v1/models/{id:path}`, `PUT /admin/v1/models/{id:path}`, `PUT /admin/v1/models/{id:path}/capabilities`, `DELETE /admin/v1/models/{id:path}` |
| Quotas & Cooldowns | Global policy, per-model dims (with wall-clock reset fields), cooldown policy, clear active cooldown | `GET /admin/v1/quotas`, `PUT /admin/v1/quotas`, `PUT /admin/v1/quotas/models/{id:path}`, `GET /admin/v1/cooldowns`, `PUT /admin/v1/cooldowns`, `PUT /admin/v1/cooldowns/models/{id:path}`, `DELETE /admin/v1/cooldowns/active/{p}/{id:path}` |
| Routing Policy Editor | View/update weights, ceiling & fallbacks; server-side ranking preview | `GET /admin/v1/routing/weights`, `PUT /admin/v1/routing/weights`, `GET /admin/v1/routing/fallbacks`, `PUT /admin/v1/routing/fallbacks`, `POST /admin/v1/routing/preview` **(new)** |
| Decision Explorer | Search/paginate past `free` decisions; view candidate scores & exclusions | `GET /admin/v1/decisions` **(new)**, `GET /admin/v1/decisions/{id}` **(new)** |
| Audit Log | Filter/paginate append-only audit events; prune expired rows | `GET /admin/v1/audit`, `POST /admin/v1/audit/prune` |

Note: `/admin` and non-asset `/admin/*` HTML routes serve only the content-free
shell/screen skeletons; they never read SQLite, call `AdminService`/
`StorageBackend`, or render operational data fragments. Static assets are
content-free. All operational reads/mutations go directly from browser JS to
`/admin/v1/*` with `Authorization: Bearer`.

## Provider Platform Architecture

### Declarative `ProviderTemplate` Schema

New module: `src/free_router/providers/templates.py` (strict, frozen Pydantic
models, `extra="forbid"`). Packaged template YAML lives in a **separately named**
directory `src/free_router/providers/template_definitions/` so it never
collides with the Python module path `providers/templates.py`.

- `ProviderProtocol = Literal["openai_compatible", "custom"]`
- `AuthScheme = Literal["bearer"]`
- `ProviderQuirks`:
  - `include_usage_in_stream: Literal["when_requested", "always", "never"] = "when_requested"`
  - `supports_system_role: bool = True`
  - `max_temperature: float | None = None` *(metadata; temperature not forwarded yet)*
  - `error_envelope_variant: Literal["openai", "message_only"] = "openai"`
  - `retry_after_header: str = "Retry-After"`
- `ProviderCompliance`:
  - `tos_url: str | None = None`
  - `tos_reviewed_at: str | None = None`
  - `pooling_policy: Literal["unknown", "prohibited", "permitted"] = "unknown"`
  - `min_request_interval_ms: int = Field(default=0, ge=0)` *(requested floor;
    conservative mode enforces `max(this, CONSERVATIVE_MIN_REQUEST_INTERVAL_MS)`)*
  - `notes: str | None = None`
- `SuggestedModel` (strict, frozen, `extra="forbid"`):
  - `id: str` (non-empty; unique within the template list)
  - `display_name: str | None = None`
  - `capabilities: Capabilities | None = None`
  - `quota: list[QuotaDimension] = []`
- `ProviderTemplate`:
  - `name: str` (validated `^[a-z][a-z0-9_]*$`)
  - `display_name: str`
  - `protocol: ProviderProtocol`
  - `base_url: str | None = None` *(required `https://` for `openai_compatible`)*
  - `chat_path: str = "/v1/chat/completions"`
  - `models_path: str | None = "/v1/models"`
  - `auth_scheme: AuthScheme = "bearer"`
  - `extra_headers: dict[str, str] = {}` *(restricted to explicit safe allowlist)*
  - `quirks: ProviderQuirks = ProviderQuirks()`
  - `compliance: ProviderCompliance = ProviderCompliance()`
  - `default_capabilities: Capabilities | None = None`
  - `default_quota: list[QuotaDimension] = []`
  - `suggested_models: list[SuggestedModel] = []`
  - `status: Literal["draft", "validated", "active"] = "draft"`

Provenance uses the existing enum vocabularies without conflation:
`Capabilities` uses `published | measured | assumed` (with `source` required for
verified values and forbidden for `assumed`), while `QuotaDimension` uses
`published | measured | placeholder`. Unverified templates use `assumed`
capabilities and `placeholder` quotas.

Forbidden names (`api_key`, `api_keys`, `secret`, `token`, `key_cap`,
`env_var`, `env_var_name`) are rejected both by `extra="forbid"` and explicit
validator messages explaining ADR-0002 / `CONSTITUTION.md` §6.1.

Template discovery loads the **catalog**: built-in YAML definitions packaged in
`src/free_router/providers/template_definitions/` (starting with `groq.yaml`,
`cerebras.yaml`, `sambanova.yaml`, `openrouter.yaml`, `zai.yaml`) plus optional
operator-added catalog templates from a configured directory
(`ROUTER_TEMPLATES_DIR`). Catalog entries are discovery/registration inputs only;
they do not become supported providers until registered. Registered snapshots
live in `managed_configs` under `resource_type = "provider_template"`.

### Provider Registration Lifecycle and Dynamic Registry

- Add `ManagedResourceType.PROVIDER_TEMPLATE = "provider_template"` in
  `storage/models.py`. Each registered provider record stores the full validated
  snapshot copy of its `ProviderTemplate` JSON keyed by provider name; editing a
  catalog YAML file later does not alter it.
- `POST /admin/v1/providers` accepts strict
  `{template, expected_revision}` (also honoring `If-Match`) and:
  1. resolves a known catalog `openai_compatible` template (`404
     template_not_found` if absent, `422 template_not_registrable` for
     `protocol: "custom"`, `409 provider_exists` for built-in custom adapter
     collisions);
  2. validates and snapshots the template;
  3. atomically upserts the managed `provider_template` record, sets/creates the
     managed `provider` policy record to `{"enabled": false}`, advances the
     deployment revision, and appends audit action `provider.register` (or
     `provider.reregister` with no secrets) in one transaction;
  4. creates **no** key or model records and returns the provider detail view.
- Re-registration of an existing registered provider requires the provider to be
  disabled (`409 provider_enabled` otherwise), replaces its snapshot copy, keeps
  it disabled, and clears the in-memory health-check pass.
- Introduce an immutable per-snapshot provider registry (built from built-in
  custom adapters plus managed `provider_template` records) attached to
  `RuntimeSnapshot`. `build_effective_config` validates `model.provider` against
  that registry; `supported_providers(registry)` and
  `build_adapter(provider, http_client, registry=...)` resolve registered
  template providers to `OpenAICompatibleAdapter(template=snapshot, ...)`.
  Existing `google`/`mistral` adapters and config remain unchanged.
- M7 provides enable/disable only through existing `PUT
  /admin/v1/providers/{provider}`; there is **no provider delete endpoint**.
  Disabling blocks routing while preserving keys, models, and the registered
  snapshot across restart; managed model overrides remain deletable via existing
  model endpoints.

### Generic `OpenAICompatibleAdapter` and Shared Pacing

New modules: `src/free_router/providers/openai_compat.py` and
`src/free_router/providers/pacing.py`:

- `OpenAICompatibleAdapter` constructed with `(template: ProviderTemplate,
  http_client: httpx.AsyncClient)`.
- Reuses `providers/sse.py`, `providers/timeout.py`, `quota/breaker.py`,
  `quota/cooldown.py`, and `core/debug_logging.py`.
- Supports unary `chat_completion` and streaming `stream_chat_completion` with
  tools, tool history, vision inline/URL parts, `response_format`
  (`json_object`/`json_schema`), usage extraction, finish-reason normalization,
  and standardized error classification.
- **Shared pacer:** `ProviderPacer` is owned by the runtime snapshot/application
  state (not constructed per request) and enforces monotonic per-provider spacing
  via async locks/timestamps across every unary or streaming attempt, retries,
  and health-check probes without blocking other providers. Effective interval:
  `max(template.compliance.min_request_interval_ms, CONSERVATIVE_MIN_REQUEST_INTERVAL_MS)`
  for `pooling_policy in {"unknown", "prohibited"}`, where the code constant is
  `CONSERVATIVE_MIN_REQUEST_INTERVAL_MS = 1000`; for `"permitted"`, the
  template's positive interval if any, otherwise 0. `unknown` is the default and
  cannot be lowered by the template. Existing `google`/`mistral` reviewed
  behavior from ADR-0003 is unchanged.
- `build_adapter` resolution order: registered custom adapters (`google`,
  `mistral`), then registered `openai_compatible` snapshot in the supplied
  snapshot registry, otherwise `UnsupportedModelError`. Raw catalog templates
  are never resolved without registration.

`MistralAdapter` remains untouched initially to guarantee zero regression; shared
helper extraction is optional and only if strictly simpler.

### Config-Driven Wall-Clock Quota Resets

In `src/free_router/quota/dimensions.py`, `src/free_router/quota/wall_clock.py`
(new pure helpers), and `src/free_router/quota/tracker.py`:

- Add optional fields to `QuotaDimension`, permitted only when
  `reset == WindowReset.FIXED` and `window_seconds == 86400`:
  - `reset_timezone: str | None = None` *(validated with `zoneinfo.ZoneInfo`)*
  - `reset_time_of_day: str | None = None` *(validated
    `^([01]\d|2[0-3]):[0-5]\d$`, requires `reset_timezone`, defaults to `"00:00"`
    when `reset_timezone` is provided)*
- Reject either field on `ROLLING`, reject wall-clock fields when
  `window_seconds != 86400`, and reject `reset_time_of_day` without
  `reset_timezone`.
- Add pure helpers producing the half-open local bucket `[start, end)` and
  `next_wall_clock_reset(now_utc, tz_name, time_of_day) -> datetime` by
  converting the local calendar date/time through `ZoneInfo(tz_name)` and back
  to UTC. Spring-forward (23-hour) and fall-back (25-hour) local days calculate
  exact local boundary instants rather than adding 24 hours; nonexistent local
  target times advance to the first valid instant and ambiguous times use the
  earlier occurrence (`fold=0`).
- Update `quota/tracker.py` so wall-clock fixed dimensions use the wall bucket
  consistently in live accounting and persistence:
  - `_Entry` retains monotonic `at` (for rolling windows/spacing) **and** the
    wall-clock `wall_at` captured at reservation/reconciliation;
  - `_Window.used(now)`, `has_room(now, additional)`, `bucket_of`,
    `bucket_end`, and `prune` use the wall-clock bucket for wall-clock
    dimensions (prune keeps entries with `wall_at >= current bucket start`, so
    a 25-hour DST day never drops live entries); `snapshot_usage()`,
    `available()`, and `daily_requests_exhausted()` inherit the same bucket
    logic via `used`/`has_room`;
  - `QuotaTracker.reconfigure` dimension identity includes
    `(resource, window_seconds, reset, reset_timezone, reset_time_of_day)` so a
    timezone/time-of-day change does not reuse entries under different
    boundaries;
  - `export_windows()` writes `reset_at` as the computed UTC boundary ISO string
    and wall-clock entry timestamps; `import_windows()` matches by current
    configured dimension, validates `reset_at` against the current computed
    boundary, and keeps only entries inside the current wall-clock bucket;
  - existing `quota_windows` columns/keys remain unchanged (no migration);
  - legacy `FIXED` dimensions without the new fields keep monotonic-epoch
    bucket arithmetic unchanged.
- Add `tzdata` to runtime dependencies/`uv.lock` so IANA timezone data works in
  `python:3.13-slim` without relying on system packages; test/container smoke
  explicitly exercises `America/Los_Angeles`.

### Health Check Runner and Enablement Gate

New module: `src/free_router/providers/health_check.py`:

- Pure orchestration accepting a registered provider snapshot (or custom adapter
  spec), `KeyManager` / credential lookup, `CooldownManager`, the shared
  `ProviderPacer`, `httpx.AsyncClient`, and strict options (`model_id`,
  `key_alias`, `check_models_list`, `check_completion`, `check_streaming`,
  `check_tools`, `bypass_cooldown`).
- Stage order/status and report fields follow spec § 8: `template_valid`,
  `credentials_present`, optional `connectivity_models_list`, `unary_completion`,
  optional `streaming`, optional `tool_calling`; `overall_status` is `pass` only
  when the three mandatory stages execute and pass and every requested stage
  passes, `warn` when no failure prevents a gating-eligible run (for example
  cooldown skips completion or probes disabled), `fail` on any executed failure.
  `gating_eligible` is true only for `pass`.
- `bypass_cooldown` (default `false`) is the only bypass flag; it permits probes
  during an active cooldown and never bypasses missing credentials, key caps,
  strict $0/free-tier targets, template validation, or pacing.
- Never prints or returns secret values or raw upstream response bodies. Reuses
  the production adapter/dispatch path and shared pacer so probes test the exact
  code path real traffic uses.
- Store the latest in-memory report summary and a pass record in
  `app.state`/a lightweight `HealthCheckState` keyed by provider; include the
  provider definition identity (registered template snapshot digest for template
  providers, built-in adapter identity for custom providers) and the provider's
  key-metadata state at check time in the pass record. The record is lost on
  restart and cleared on template re-registration or any create/rotate/status/
  delete key mutation for that provider.
- `AdminService.set_provider_enabled(..., enabled=True, ...)` checks the gate
  inside its mutation lock: allow when the provider is already enabled in the
  current snapshot, otherwise require a matching current-process
  `gating_eligible` pass; a refusal raises `409 health_check_required` and is
  audited as a rejected `provider.update` before any record write. There is no
  `require_validated`/bypass flag. UI shows last-check state/timestamp and links
  to the health-check panel when blocked.

## Packaging and Static Assets

- Package layout under `src/free_router/ui/`:
  - `routes.py` — FastAPI router mounted at `/admin` serving the content-free
    Jinja2 shell/screen skeletons and static files via `StaticFiles` with
    explicit security headers. It never imports/reads `AdminService`,
    `StorageBackend`, SQLite, quota/routing internals, and defines **no**
    server-rendered data fragment routes.
  - `templates/` — Jinja2 base layout + static screen skeleton templates
    (`index.html`, `overview.html`, `keys.html`, `providers.html`, `quotas.html`,
    `routing.html`, `decisions.html`, `audit.html`) containing markup/chrome
    only, zero injected operational context data.
  - `static/` — vendored `htmx.min.js` (pinned version + SHA-256 recorded in
    `static/VENDOR.md`), `app.js` (small token-gate, `Authorization` header
    injection for `fetch`/HTMX via `htmx:configRequest`, `401` reset, key-modal
    clearing, safe DOM APIs `textContent`/`createElement` for all server
    strings, SVG chart/gauge helpers — **zero** scoring or validation logic),
    `app.css` (responsive clean single-operator layout, dark/light safe CSS
    variables). HTMX is available for shell interactions but carries no
    operational data and targets only `/admin/v1/*` JSON endpoints via JS.
- Dependencies added to `pyproject.toml` / `uv.lock`: `jinja2` and `tzdata`
  (small, pure packages, no Node toolchain).
- `hatchling` packages `src/free_router/ui/**` and
  `src/free_router/providers/template_definitions/**` inside the wheel. Verify
  `Dockerfile` includes templates/static/timezone data cleanly and passes
  `make docker` with non-root user `10001:10001` and Python 3.13.

## Components Affected

- `pyproject.toml` & `uv.lock` — add `jinja2` and `tzdata`.
- `src/free_router/db/schema.py` & `src/free_router/migrations/versions/0006_*.py` —
  nullable `request_id` column + index on `telemetry_observations`.
- `src/free_router/storage/models.py`, `protocol.py`, `sqlite.py` —
  `DecisionRecord`, `DecisionQuery`, `WindowedStatsSummary` (or extended
  `ObservationSummary`), `ManagedResourceType.PROVIDER_TEMPLATE`.
- `src/free_router/core/telemetry.py` — `request_id` on `Observation` and
  enriched `DecisionSnapshot` (`requested`, `score`, `contributions`,
  `estimates`, `excluded`, per-candidate `contributions`/`observed`).
- `src/free_router/api/main.py` & middleware — bounded inbound `X-Request-ID`
  validation (1–128 chars `[A-Za-z0-9._:-]`, otherwise UUID hex) used in
  responses/logs/DB; mount UI router at `/admin`; security headers middleware;
  initialize provider registry, shared pacer, and health-check state in
  lifespan.
- `src/free_router/core/routing.py` — expose pure preview helper reusing
  existing selection/scoring functions; pass `request_id` into observation hook.
- `src/free_router/core/admin.py`, `src/free_router/api/admin_routes.py`,
  `src/free_router/api/admin_schemas.py` — decision explorer schemas/filters,
  analytics window, strict routing preview schema, catalog/template provider
  registration snapshot lifecycle, health check + gate.
- `src/free_router/core/snapshot.py` — immutable per-snapshot provider registry;
  effective config validates model providers against custom adapters + managed
  `provider_template` snapshots; provider enable gate interaction.
- `src/free_router/ui/` — Jinja2 static shell/skeletons, routes, vendored HTMX,
  JS/CSS.
- `src/free_router/quota/dimensions.py`, `wall_clock.py`, `tracker.py`,
  `persistence.py` — configurable wall-clock fields, DST-safe bucket helpers,
  live bucket accounting/prune, persistence/restore parity (`quota_windows`
  schema unchanged).
- `src/free_router/providers/templates.py`, `openai_compat.py`, `pacing.py`,
  `health_check.py`, `base.py`, `registry` wiring in snapshot/dispatch, and
  `providers/template_definitions/*.yaml` — template schema, `SuggestedModel`,
  generic adapter, shared pacer, health check runner/gate, dynamic lookup, and
  5 candidate templates.
- `docs/PROVIDER_ADAPTER_GUIDE.md` & `docs/providers/<name>.md` — developer
  guide and per-provider TOS/eligibility checklists.
- `tests/` — unit, API, UI shell/security, template/lifecycle, generic adapter,
  pacing, wall-clock reset, health-check/gating, migration, and
  backward-compatibility tests.

## Data / Persistence Changes

- **Alembic revision `0006`:**
  - `ALTER TABLE telemetry_observations ADD COLUMN request_id VARCHAR NULL`
  - `CREATE INDEX ix_telemetry_observations_request_id ON telemetry_observations (request_id)`
- **JSON shape extension** in existing `telemetry_observations.decision` column
  (no column change): add `requested`, `score`, `contributions`, `estimates`,
  `excluded`, and per-candidate `contributions` + `observed`. Readers tolerate
  older rows missing these fields cleanly.
- **Managed provider snapshots:** persisted in existing `managed_configs` under
  `resource_type = "provider_template"` keyed by provider name, alongside the
  existing `provider` policy record with `{"enabled": false}`; no new table
  required. Health-check pass state is deliberately in-memory only.
- **No schema change for `quota_windows`:** wall-clock reset uses existing
  `reset_kind`, `reset_at`, and wall-clock `entries` JSON fields.
- **No new database or external store.** SQLite remains the single store
  (ADR-0014).

## External Integrations

- Candidate free-tier provider APIs (Groq, Cerebras, SambaNova, OpenRouter,
  Z.ai) accessed only through `OpenAICompatibleAdapter` when explicitly enabled
  by an operator with credentials.
- Automated test suite and CI use fake HTTP transports (`respx`) only; **zero**
  live provider calls or credentials in CI (`make test-hermetic`).
- Manual live validation for Groq, Cerebras, and SambaNova occurs once in Batch
  4 and is recorded with date, source URLs, observed limits/headers, and
  outcomes.

## Error Handling

- Template validation, env-var/secret rejection, duplicate/shadowed name checks,
  non-HTTPS URL rejection, and invalid timezone/`HH:MM` return `422` via the
  standard Admin error envelope.
- Missing/invalid bearer token returns `401` and triggers immediate UI token
  clear and auth-gate reset.
- Stale deployment revisions return `409` on every mutation (including provider
  registration via template).
- Health check probe errors are caught per stage, mapped to safe error
  categories, and returned as `200` with `overall_status: "fail"` (never leaking
  secrets or raw response bodies).
- Unconfigured Admin API returns `503 admin_unconfigured` on `/admin/v1/*` and a
  clean disabled notice on `/admin`.

## Testing Strategy

### Batch 1 — Admin API extensions (decisions, analytics, preview)

- Migration `0005 → 0006` adds nullable `request_id` cleanly; legacy rows stay
  readable.
- Enriched `DecisionSnapshot` captures `contributions`, `observed`, and
  `excluded` reasons with zero prompt/completion text.
- `GET /admin/v1/decisions` filters (`request_id`, `model`, `provider`,
  `outcome`, `since`, `until`), pagination, ordering, and legacy-row fallback.
- `GET /admin/v1/stats?window=` accuracy across `1h`, `24h`, `7d`, `30d`, `all`,
  plus empty-history zero-division safety and M6 backward compatibility.
- `POST /admin/v1/routing/preview` parity with `core/routing.py` and proof of
  zero state/revision/quota/audit mutation.

### Batch 2 — Web UI shell, screens, security & packaging

- Unauthenticated `GET /admin` exposes zero operational data; CSP,
  `nosniff`, `Referrer-Policy` headers asserted on HTML and assets.
- Auth gate stores token in `sessionStorage` only; `401` clears token and view;
  `503 admin_unconfigured` renders a clean disabled notice.
- HTML routes and every static screen skeleton/partial are content-free; tests
  assert no HTML route imports/calls `AdminService` or `StorageBackend` and no
  operational data is embedded pre-auth. `/admin/v1/*` returns JSON only (no
  server-rendered data fragments).
- Key-modal / UI DOM rendering never echoes secrets; all server strings render
  via `textContent`/`createElement` (XSS tests for model IDs, audit
  `reason_code`, and decision `detail`).
- Vendored HTMX and all static assets serve offline with zero external URLs.
- All UI mutations attach `If-Match` / `expected_revision` and surface `409`
  conflicts cleanly; enabling a provider blocked by the health gate shows
  `health_check_required` with a link to the health-check panel.
- Policy Editor JS contains no scoring math (calls `/admin/v1/routing/preview`);
  Decision Explorer filters by selected model and marks legacy rows.
- Wheel/package inspection confirms static shell/assets + `template_definitions/`
  ship cleanly.

### Batch 3 — Provider templates, `OpenAICompatibleAdapter`, lifecycle & wall-clock resets

- `ProviderTemplate` and `SuggestedModel` strict validation: rejects secrets,
  env-var overrides, `key_cap`, non-HTTPS URLs, disallowed headers, duplicate
  suggested model ids, and name collisions with `google`/`mistral`; rejects
  `assumed` capabilities with a source and conflated quota provenance.
- `OpenAICompatibleAdapter` with `respx` fake transport: unary, streaming SSE,
  tool calls (single/multi-turn/streamed), vision, structured output, `429` +
  `Retry-After`, `401`/`403`, `400` validation vs context-length, `5xx`,
  timeouts, malformed JSON, and quirk flags.
- Shared `ProviderPacer`: `unknown`/`prohibited` providers enforce
  `max(template interval, CONSERVATIVE_MIN_REQUEST_INTERVAL_MS)` even when the
  template requests `0`; `permitted` providers only honor positive configured
  intervals; pacing applies across concurrent requests/retries/probes and never
  blocks other providers; existing `google`/`mistral` behavior unchanged.
- Provider registration/lifecycle: `POST /admin/v1/providers` creates a disabled
  provider snapshot copy only (no keys/models); catalog edits after registration
  do not affect the snapshot; re-registration requires disabled state and
  replaces the snapshot; active provider re-registration returns `409
  provider_enabled`; `protocol: custom` returns `422 template_not_registrable`;
  no provider delete endpoint; disable preserves keys/models/snapshot across
  restart; model overrides remain deletable. `supported_providers()` and
  `build_adapter()` resolve only registered snapshots (never raw catalog
  entries).
- Synthetic OpenAI-compatible provider onboarded end-to-end via template config
  only with zero new adapter class and zero `core/routing.py` edits; unlisted
  provider inherits `key_cap = 2`.
- `QuotaDimension` wall-clock resets: `UTC`, `America/Los_Angeles` spring-forward
  (23h day) and fall-back (25h day); rejection on `ROLLING`, non-86400 `FIXED`,
  time-of-day without timezone, invalid tz/time; live `used()`, `has_room()`,
  `snapshot_usage()`, `available()`, `daily_requests_exhausted()` reset at exact
  local boundaries; `prune()` retains all entries across a 25-hour fall-back
  day; persistence export/import preserves usage before a boundary, discards
  after a boundary, and rejects mismatched `reset_at`; dimension reconfiguration
  starts a fresh identity; legacy `FIXED` backward compatibility.
- `tzdata` dependency present in wheel metadata/lockfile and Docker test (Batch
  5) resolves `America/Los_Angeles` inside `python:3.13-slim`.

### Batch 4 — Health check runner, gating, templates, live validation & docs

- Health check runner staged tests (fake transport): full pass,
  `model_id` required when completion/streaming/tools requested, auth fail skips
  downstream, streaming/tool failures, `429` + `Retry-After` handling, cooldown
  causes `warn`/`skipped` unless `bypass_cooldown: true`, `bypass_cooldown` never
  bypasses credentials/key caps/template validation/strict $0/pacing, zero
  secret/body leaks, and no auto-enablement.
- Enablement gate: newly registered or disabled provider enable returns `409
  health_check_required` (audited rejected) until a current-process pass; pass
  authorizes enable; pass is invalidated on restart simulation, template
  re-registration, and key create/rotate/status/delete; pass survives
  disable→enable within one process; already-enabled M6 providers stay enabled
  without a retroactive check; no `require_validated` bypass flag; UI shows the
  gate requirement and last-check state.
- Built-in template load test verifying all 5 templates (Groq, Cerebras,
  SambaNova, OpenRouter, Z.ai) parse strictly, carry `assumed`/`placeholder`
  provenance honestly, contain no secrets, and stay disabled in default
  `config.yaml`; OpenRouter/Z.ai are `draft`.
- Manual live validation report (operator-run, outside CI) for Groq, Cerebras,
  and SambaNova recorded in docs/tasks with dates and observed limits/headers.
- Developer guide and TOS checklists lint cleanly.

### Batch 5 — Deployment, smoke check & milestone close-out

- `make check`, `make test-hermetic`, and `make docker` green.
- Container smoke check: non-root `10001:10001`, `/health` returns `200`,
  `/admin` loads static shell/CSS/JS/HTMX offline with zero external requests,
  unauthenticated `/admin/v1/*` returns `401`, authenticated read returns `200`,
  and `America/Los_Angeles` resolves via bundled `tzdata`.
- Full scenario traceability (Scenarios 1–15) and milestone report
  distinguishing merged-to-`M7`, merged-to-`main`, and closed states.

## Risks / Tradeoffs

- **Template schema drift vs real provider quirks.** Mitigated by closed,
  well-tested quirk flags and an explicit escape hatch to `protocol: "custom"`
  Python adapters.
- **Live free-tier availability changes.** Groq/Cerebras/SambaNova rate limits,
  models, or TOS can change; Batch 4 records dated evidence and marks anything
  unverified as `assumed` capabilities / `placeholder` quotas.
- **Browser `sessionStorage` UX.** Operator re-enters the bearer token per new
  tab. Accepted trade-off to keep a single auth mechanism and avoid cookie/CSRF
  machinery (ADR-0018).
- **Percentile latency query cost on SQLite.** Single-user observation volume is
  bounded by `max_observations` (default 10,000), making in-Python percentile
  calculation over windowed rows fast and simple; revisit only on measured slow
  queries.
- **Health check consumes minimal quota.** Mitigated by making probes strictly
  operator-triggered, offering 0-cost pre-checks first, and displaying an
  explicit quota-use note in the UI.
- **M7 vs M8 branch merge order.** Numbering (`009-`, `ADR-0018/0019`, `T153+`)
  avoids file and ID collisions regardless of merge order; `db` migration `0006`
  is owned by M7 (M8 requires no migration).

## Architectural Decisions

- Content-free Jinja2 shell + screen skeletons + vendored HTMX at `/admin`;
  all operational data/mutations consumed directly from `/admin/v1/*` JSON,
  bearer token in `sessionStorage`, zero Node build stage, zero parallel UI
  logic (**ADR-0018**).
- Declarative `ProviderTemplate` + single generic `OpenAICompatibleAdapter`;
  custom adapters retained for non-OpenAI protocols. Registered providers store
  an immutable snapshot copy; M7 lifecycle is enable/disable only with a
  process-local health-check enablement gate (**ADR-0019**).
- Config-driven wall-clock quota resets via stdlib `zoneinfo` (+ `tzdata`) on
  `QuotaDimension`; DST-safe local buckets drive live `used`/`has_room`/`prune`
  and persistence; no code-driven reset plugins (**ADR-0019**).
- Compliance key caps and env-var derivation stay in code (`_KEY_CAPS`,
  ADR-0002, `CONSTITUTION.md` §6.1); `unknown`/`prohibited` pooling policy
  enforces a code-owned non-zero pacing floor regardless of template value.
- Candidate templates ship disabled by default with honest provenance; live
  validation covers Groq, Cerebras, and SambaNova; OpenRouter and Z.ai remain
  draft until verified.
- Single SQLite store retained with Alembic revision `0006` adding nullable
  `request_id` to `telemetry_observations`.

## Sequencing

| Batch | Issue | Scope |
| :--- | :--- | :--- |
| 0 | #41 | Design, UI→API mapping, spec, plan, tasks, ADR-0018, ADR-0019 |
| 1 | #32 | Admin API extensions: decisions (`request_id` + enriched snapshot), analytics windows, routing preview |
| 2 | #32 | Web UI static shell (Jinja2 + vendored HTMX at `/admin`), all screens via `/admin/v1/*`, CSP/security, static packaging |
| 3 | #33 | `ProviderTemplate` + `SuggestedModel` schema, `OpenAICompatibleAdapter`, shared pacing, template registration/lifecycle snapshot API, wall-clock quota resets, dynamic registry |
| 4 | #33 | Health check runner + enablement gate (API + UI), 5 candidate templates + TOS checklists, live validation (Groq/Cerebras/SambaNova), adapter guide |
| 5 | #31 | End-to-end verification, `make check`, `make test-hermetic`, `make docker`, container smoke check, milestone report |

Dependency order: design → Admin API extensions → Web UI → provider platform
core → health checks & validation → close-out.
