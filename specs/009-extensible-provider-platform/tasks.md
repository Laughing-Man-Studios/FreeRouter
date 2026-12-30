# Task Breakdown: M7 Extensible Provider Platform & Web UI

**Feature ID:** `009-extensible-provider-platform`
**Planning issue:** #41 (parent epic #31)
**Child issues:** #32 (Web Management Dashboard UI), #33 (Streamlined Provider
Onboarding Framework & Capability Templates)
**Companion documents:** `spec.md` (behavioral contract), `plan.md` (approach)
**Design ADRs:** ADR-0018 (content-free Web UI shell consuming Admin API at
`/admin`), ADR-0019 (declarative provider templates, generic OpenAI-compatible
adapter, config-driven quota resets)

Task numbers begin at **T153** to avoid colliding with M8's planned `T131–T152`
on branch `M8-Batch0-Design`. Implementation batches map to child issues `#32`
and `#33` and close out under epic `#31`.

## Ordering Rationale

```text
Batch 0  design, UI->API mapping, spec/plan/tasks and ADRs (#41)
              │
              ▼
Batch 1  Admin API extensions: decisions, analytics windows, routing preview (#32)
              │
              ▼
Batch 2  Web UI content-free shell (Jinja2 + vendored HTMX at /admin) via /admin/v1/* (#32)
              │
              ▼
Batch 3  ProviderTemplate registry/lifecycle, OpenAICompatibleAdapter, pacing, wall-clock resets (#33)
              │
              ▼
Batch 4  health check runner + enablement gate, candidate templates, TOS checklists & live validation (#33)
              │
              ▼
Batch 5  end-to-end verification, container smoke check & milestone report (#31)
```

Admin API extensions land before the Web UI so no screen duplicates backend
logic or invents temporary client-side calculations. The generic
`OpenAICompatibleAdapter` and `ProviderTemplate` schema land before health
checks and candidate templates so the runner tests the exact production path.
Candidate templates ship disabled by default so `make test-hermetic` stays green
throughout every batch.

## Batch 0: Milestone Design (planning, no code)

**Maps to GitHub Issue:** `#41 [M7] Milestone Planning & Provider Platform Design`

Boxes are checked when the design PR is merged, not when drafts are written.

- [ ] **T153: Author the M7 specification, implementation plan, task breakdown,
  and ADRs.** Cover UI→Admin API mapping with no parallel UI logic and a
  content-free HTML shell (no server-rendered data fragments), bearer-token auth
  in `sessionStorage`, Jinja2 + vendored HTMX packaging at `/admin`, declarative
  `ProviderTemplate` + `SuggestedModel` + catalog-vs-registered snapshot
  lifecycle (register disabled, no auto models/keys, re-register disabled only,
  enable/disable only, no provider delete), generic `OpenAICompatibleAdapter`,
  mandatory code-enforced conservative pacing for unknown/prohibited pooling
  policy, config-driven wall-clock `QuotaDimension` resets (DST 23/25h, live
  bucket/prune/restore, `tzdata`), per-provider TOS/eligibility checklist,
  process-local health check runner + enablement gate (with M6 already-enabled
  compatibility), routing decision explorer (bounded `request_id`, selected-model
  filter, legacy rows), focused single-user analytics, server-side preview,
  candidate template scope, and explicit non-goals. ADR-0018 records the Web UI
  architecture; ADR-0019 records provider templates, lifecycle, generic adapter,
  pacing, health gating, and config-driven quota resets.
- [ ] **T154: Confirm all design choices from #41.** Record confirmed choices
  for branch/numbering (`M7-Batch0-Design`, `specs/009-*`, `ADR-0018/0019`,
  `T153+`), config-only OpenAI-compatible onboarding vs custom adapters,
  config-driven quota resets vs code plugins, template registration lifecycle
  (C11), health-check gating, target guided onboarding workflow, and confirmed
  defaults C1–C11 (with C6 recorded as target workflow) in `spec.md`
  § *Clarifications Recorded*.
- [ ] **T155: Verify design traceability and stop for design review.** Confirm
  every acceptance criterion in #41, #32, #33, and #31 maps to `spec.md`,
  `plan.md`, and this task breakdown; confirm markdown lint is clean; confirm no
  changes were made to `ROADMAP.md`, `CONSTITUTION.md`, or existing specs.
  **STOP for design review before Batch 1 starts implementation.**

**Verification & Stop:**

1. Every #41 task, acceptance criterion, non-goal, and open question maps to the
   design docs and ADRs.
2. All core invariants preserved: strict $0, privacy-by-default, no parallel UI
   logic, code-enforced compliance caps, credential-free defaults.
3. `specs/009-extensible-provider-platform/` and ADR-0018/0019 pass
   `markdownlint`.
4. No production code changed in Batch 0.

---

## Batch 1: Admin API Extensions (Decisions, Analytics, Preview)

**Maps to GitHub Issue:** `#32 [M7] Web Management Dashboard UI` (backend API
prerequisites)

**Depends on:** Batch 0 design review and merge.

- **T156:** Add Alembic revision `0006` adding nullable `request_id` column and
  index on `telemetry_observations`. Enforce inbound `X-Request-ID` validation
  (1–128 chars `[A-Za-z0-9._:-]`, otherwise generate UUID hex) across response
  headers, structured logs, and persistence. Update `db/schema.py`,
  `core/telemetry.py`, and request-recording paths to populate `request_id` and
  enrich `DecisionSnapshot` with `requested`, `score`, `contributions`,
  `estimates`, `excluded`, and per-candidate `contributions` + `observed`
  metadata (strictly metadata-only, no prompt/completion content). Keep reads
  tolerant of legacy M5/M6 rows missing new fields.
- **T157:** Extend `MetricsRepository` (`storage/protocol.py`, `sqlite.py`,
  `storage/models.py`) and `AdminService` with `list_decisions` / `get_decision`
  and time-windowed statistics rollups (`1h`, `24h`, `7d`, `30d`, `all`). Add
  `GET /admin/v1/decisions` with exact `request_id`, selected-model `model`
  (matching `decision.selected`, not literal `free` or provider-native
  `model_id`), `provider`, `outcome`, timezone-aware `since`/`until`
  (`since <= created_at < until`), `limit`/`offset`; list returns
  `{items, total, limit, offset, next_offset}` newest-first by
  `created_at DESC, id DESC` with `legacy` and `excluded_count`. Add
  `GET /admin/v1/decisions/{id}` returning normalized detail (`null` for absent
  legacy fields, `404 decision_not_found` for unknown/`decision = NULL`) and
  optional `window` parameter on `GET /admin/v1/stats` returning request count,
  rate/min, outcome counts, latency summary (avg/p50/p95), and token estimation
  error ratio. Preserve M6 response shape when `window` is omitted.
- **T158:** Add server-side `POST /admin/v1/routing/preview` with the strict
  schema (`weights`, `latency_ceiling_ms`, nested `requirements`:
  `input_tokens`, `reserved_output`, `requires_streaming`, `requires_tools`,
  `requires_vision`, `requires_json_schema`; unknown fields `422`) reusing pure
  functions from `core/routing.py` against the active snapshot/observations and
  a read-only eligibility overlay. Response returns `200` with `selected: null`
  and populated `excluded` when no model survives; `422 routing_not_configured`
  if routing is not configured. Guarantee zero mutation of config, revision,
  quota windows, or audit logs.
- **T159:** Test migration `0005 → 0006`, legacy-row compatibility (including
  `request_id = NULL` exclusion under filter and normalized `null` detail
  fields), bounded `request_id` validation/replacement, decision
  filtering/pagination/privacy, selected-model filtering, analytics windows and
  zero-division safety, routing preview parity with `core/routing.py` (including
  all-excluded `selected: null`), invalid preview/time-range `422`s, and
  read-only guarantees.

**Batch 1 stop condition:** all new `/admin/v1/*` endpoints require bearer auth,
contain zero request content, preserve M6 backward compatibility, and pass unit
and API tests.

---

## Batch 2: Web Management Dashboard UI & Single-Container Packaging

**Maps to GitHub Issue:** `#32 [M7] Web Management Dashboard UI`

**Depends on:** Batch 1 Admin API extensions.

- **T160:** Add `jinja2` dependency to `pyproject.toml` / `uv.lock`. Vendor
  pinned `htmx.min.js` under `src/free_router/ui/static/` (recording version and
  SHA-256 in `VENDOR.md`). Create `src/free_router/ui/routes.py` mounted at
  `/admin` with strict security headers (`Content-Security-Policy`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`), base layout,
  static screen skeletons, responsive CSS, and `app.js` implementing the
  `sessionStorage` bearer-token gate, `Authorization` header injection
  (`fetch`/`htmx:configRequest`), `401` auto-clear reset, sign-out button, and
  password-field clearing. HTML routes serve **only** content-free
  shell/skeletons and static assets — never read SQLite, call
  `AdminService`/`StorageBackend`, return HTML data fragments, or embed
  operational data; all operational reads/mutations target `/admin/v1/*` JSON.
  Keep unauthenticated `GET /admin` completely free of operational data and
  leave `/` clear. Render all server strings via `textContent`/`createElement`.
- **T161:** Build **Overview & Analytics** screen (active/disabled providers,
  model count, live quota headroom gauges with provenance badges, active
  cooldowns/breakers, deployment revision, key-ring active version, and
  `1h`/`24h`/`7d`/`30d` analytics rollups with simple SVG/CSS visualizations) and
  **Audit Log** screen (filtered read-only table + retention prune control).
- **T162:** Build **Key Management** screen (provider-scoped metadata table,
  write-only add/rotate modals, enable/disable, delete warning when removing an
  override restores an env key, key-ring status and rotation trigger) and
  **Provider & Model Registry** screen (provider enable/disable showing health
  gate status and linking to health check when blocked, compliance key-cap
  indicator, model CRUD with capability provenance/source validation, template
  catalog inspect/register/re-register disabled-only, no provider delete
  control, and health-check panel hook from Batch 4).
- **T163:** Build **Quotas & Cooldowns** screen (global quota policy, per-model
  dimensions including optional wall-clock reset fields, global/per-model
  cooldown settings, active cooldown clear) and **Routing Policy Editor**
  (interactive weight sliders, latency ceiling, per-model fallbacks, server-side
  simulated ranking preview wired exclusively to `POST /admin/v1/routing/preview`).
- **T164:** Build **Explainable Routing Decision Explorer** screen (search by
  `request_id`, selected `model` from the decision snapshot, provider, outcome,
  UTC range; paginated list; detail view showing selected model, effective
  weights, candidate score contributions and observed inputs,
  exclusion/rejection reasons, and explicit "not recorded in earlier schema"
  indicator for missing legacy M5/M6 fields).
- **T165:** Add UI tests covering unauthenticated zero-data shell, content-free
  HTML routes (no `AdminService`/`StorageBackend` access and no HTML data
  fragments; `/admin/v1/*` JSON only), CSP/security headers,
  `sessionStorage`-only auth flow and `401` reset, `503 admin_unconfigured`
  notice, secret-free HTML/DOM, XSS-safe DOM rendering, `409` stale-revision
  conflict banner, `409 health_check_required` gate notice, offline asset
  serving (no external URLs/CDNs), and wheel packaging verification confirming
  static shell assets and `template_definitions/` ship inside the package with
  no Node stage in `Dockerfile`.

**Batch 2 stop condition:** every #32 screen works against `/admin/v1/*` with
no parallel administrative or scoring logic, loads offline from `/admin`, and
passes security/packaging tests.

---

## Batch 3: Provider Templates, Generic Adapter & Wall-Clock Quota Resets

**Maps to GitHub Issue:** `#33 [M7] Streamlined Provider Onboarding Framework &
Capability Templates` (core framework)

**Depends on:** Batch 0 design merge (can proceed independently after Batch 2).

- **T166:** Implement config-driven wall-clock quota resets in
  `quota/dimensions.py`, `quota/wall_clock.py`, `quota/tracker.py`, and
  `quota/persistence.py`. Add optional `reset_timezone` (validated IANA tz via
  stdlib `zoneinfo`) and `reset_time_of_day` (`HH:MM`, requires timezone,
  defaults to `"00:00"` when timezone is set) permitted only for
  `WindowReset.FIXED` with `window_seconds == 86400`. Reject on `ROLLING`, on
  non-86400 `FIXED`, and time-of-day without timezone. Implement DST-safe half-open
  local bucket helpers (23-hour spring-forward, 25-hour fall-back; nonexistent
  target advances to first valid instant, ambiguous uses earlier occurrence).
  Drive live `used()`, `has_room()`, `snapshot_usage()`, `available()`,
  `daily_requests_exhausted()`, bucket lookup, and `prune()` (retaining entries
  with `wall_at >= current bucket start`) from wall-clock buckets. Include
  timezone/time-of-day in dimension identity on reconfigure. Persist/restore
  computed UTC `reset_at` and wall-clock entry timestamps via existing
  `quota_windows` (no schema change): restore preserves usage before a boundary,
  empties after a boundary, and discards mismatched boundaries. Add `tzdata` to
  runtime dependencies/`uv.lock` for `python:3.13-slim`. Keep legacy monotonic
  behavior when fields are omitted.
- **T167:** Create `src/free_router/providers/templates.py` with strict frozen
  `ProviderTemplate` and `SuggestedModel` schemas (`protocol`, `base_url`,
  `chat_path`, `models_path`, `auth_scheme`, allowlisted `extra_headers`,
  `quirks`, `compliance`, `default_capabilities`, `default_quota`,
  `suggested_models`, `status`). Reject secrets, env-var overrides, `key_cap`,
  non-HTTPS URLs (except explicit test flag), duplicate suggested model ids,
  provenance misuse (`Capabilities` `published|measured|assumed`,
  `QuotaDimension` `published|measured|placeholder`), and collisions with custom
  adapters. Add catalog loader for packaged YAML under
  `src/free_router/providers/template_definitions/` plus optional
  `ROUTER_TEMPLATES_DIR`; catalog entries remain discovery-only.
- **T168:** Create `src/free_router/providers/openai_compat.py` implementing
  `OpenAICompatibleAdapter` (unary + SSE streaming, tools/tool history, vision,
  `response_format`, error classification, `Retry-After`, quirk flags) and
  `src/free_router/providers/pacing.py` implementing shared per-provider
  `ProviderPacer`. Enforce effective interval
  `max(template.compliance.min_request_interval_ms, CONSERVATIVE_MIN_REQUEST_INTERVAL_MS)`
  for `pooling_policy` `unknown`/`prohibited` (code constant 1,000 ms,
  template cannot lower) across attempts/retries/health probes; honor positive
  interval only for `permitted`; never sleep while holding quota lock or block
  other providers. Wire dynamic lookup into `providers/base.py` and snapshot
  registry so `supported_providers()`/`build_adapter()` resolve built-in custom
  adapters plus registered `provider_template` snapshots only (never raw catalog
  entries), preserving `GoogleAdapter` and `MistralAdapter` behavior unchanged.
- **T169:** Add Admin API endpoints `GET /admin/v1/provider-templates`,
  `GET /admin/v1/provider-templates/{name}`, and `POST /admin/v1/providers`
  (strict `{template, expected_revision}` / `If-Match`; register only
  `openai_compatible` catalog templates as a disabled managed
  `provider_template` snapshot copy plus `{"enabled": false}` provider policy;
  no keys/models created; `404 template_not_found`, `422
  template_not_registrable` for custom, `409 provider_exists` for built-in
  collision; audited `provider.register`/`provider.reregister`). Support
  disabled-only re-registration (`409 provider_enabled` when enabled) replacing
  the snapshot and clearing in-memory health passes; expose enable/disable only
  (no provider delete); disable preserves keys/models/snapshot across restart.
  Wire template listing/registration into the Web UI Provider Registry screen.
  Add comprehensive tests (fake HTTP transport via `respx`) covering template
  validation, compliance key-cap fallback (`2`), pacing floor with template
  `interval: 0`, `permitted` behavior, generic adapter
  capabilities/errors/quirks, snapshot stability after catalog edit,
  re-registration rules, lifecycle persistence, synthetic template-only
  onboarding with zero `core/routing.py` changes, and DST wall-clock transitions
  including live `used`/`has_room`/`prune`/restore.

**Batch 3 stop condition:** a synthetic OpenAI-compatible provider can be
registered and onboarded purely from a declarative snapshot template with no new
Python adapter class, unknown/prohibited providers cannot disable conservative
pacing from YAML, wall-clock DST resets pass live/prune/restore tests, and
existing Google/Mistral tests pass unchanged.

---

## Batch 4: Health Check Runner, Candidate Templates, Live Validation & Docs

**Maps to GitHub Issue:** `#33 [M7] Streamlined Provider Onboarding Framework &
Capability Templates` (validation, templates & docs)

**Depends on:** Batch 3 provider platform core.

- **T170:** Create `src/free_router/providers/health_check.py` implementing the
  explicit, staged health check runner (`template_valid`, `credentials_present`,
  `connectivity_models_list`, `unary_completion`, `streaming`, `tool_calling`)
  with strict $0 safety, shared provider pacing, `model_id` required when any
  completion/streaming/tool probe is enabled, `bypass_cooldown` as the only
  bypass flag (never bypasses credentials/key caps/template validation/strict
  $0/pacing), safe error categories, zero secret leaks, and process-local
  report/pass storage on `app.state`. Overall status semantics: `pass` only when
  mandatory stages execute/pass and all requested stages pass; `warn` when no
  failure but not gating-eligible; `fail` on any executed failure;
  `gating_eligible == (overall_status == "pass")`. Expose
  `POST /admin/v1/providers/{provider}/health-check` and wire the health check
  panel into the Web UI Provider Registry screen. Implement the process-local
  enablement gate in `AdminService.set_provider_enabled`: already-enabled
  providers in the current snapshot remain enable-able (M6 backward
  compatibility); disabling/new providers require a matching current-process
  `gating_eligible` pass (keyed by provider, provider definition identity, and
  key metadata state at check time); pass invalidated by restart,
  re-registration, or any key create/rotate/status/delete; pass survives
  disable→enable in one process;
  blocked enable returns `409 health_check_required` and audits rejected
  `provider.update`; no bypass flag or `require_validated` option; health checks
  never auto-enable. Add unit/API tests with fake transport covering pass, warn,
  fail, auth-fail skip chaining, streaming/tool fail, `429` + `Retry-After`,
  cooldown respect and `bypass_cooldown`, gate allow/refusal/audit, pass
  invalidation paths, already-enabled compatibility, and non-auto-enablement.
- **T171:** Add declarative candidate templates (disabled by default, outside
  active `config.yaml`, honest `assumed` capabilities / `placeholder` quotas
  until verified; OpenRouter and Z.ai `draft`) for **Groq**, **Cerebras**,
  **SambaNova**, **OpenRouter**, and **Z.ai** under
  `src/free_router/providers/template_definitions/`. Create per-provider
  TOS/eligibility checklists under `docs/providers/` covering all eight
  `ROADMAP.md` §2 items (models, limits, reset/cooldown, capabilities, streaming,
  tools, quirks, and API-key pooling TOS). Keep `config.yaml` and
  `make test-hermetic` credential-free.
- **T172:** Perform manual, operator-run live free-tier validation for **Groq**,
  **Cerebras**, and **SambaNova** (outside CI; zero live calls in automated
  tests). Record dated findings (verified base URLs, models, capabilities with
  `published`/`measured` sources, streaming/tool outcomes, observed quota/reset
  headers, quirk flags, and TOS status) in their `docs/providers/*.md`
  checklists and template status (`validated` only where actually verified).
  Document **OpenRouter** and **Z.ai** explicitly as `draft` / unverified
  templates pending credentials and TOS review.
- **T173:** Write `docs/PROVIDER_ADAPTER_GUIDE.md` covering: onboarding an
  OpenAI-compatible provider via `ProviderTemplate` catalog registration
  (disabled snapshot lifecycle) in <30 minutes, authoring and registering a
  custom `ProviderAdapter` subclass for non-OpenAI protocols, the mandatory
  eligibility/TOS checklist and conservative compliance pacing floor,
  config-driven wall-clock quota resets, running the health check runner and
  enablement gate, and the target optional guided onboarding workflow
  (`ROADMAP.md` M7). Also document `AGENTS.md` PR metadata, milestone base
  branch, project-board, and milestone integration close-out conventions where
  relevant.

**Batch 4 stop condition:** health check runner gates enablement cleanly, all 5
templates and checklists exist with honest provenance, Groq/Cerebras/SambaNova
live validation outcomes are recorded, and `make test-hermetic` remains green
with zero new credentials required.

---

## Batch 5: Verification, Container Smoke Check & Milestone Close-Out

**Maps to epic close-out:** `#31 [M7 Epic] Extensible Provider Platform & Web UI`

- **T174:** Verify every M7 acceptance scenario (Scenarios 1–15 in `spec.md`)
  maps to concrete automated tests or recorded manual evidence. Confirm strict
  $0, privacy-by-default, bounded `request_id`, code-enforced compliance caps,
  conservative pacing floor, process-local health gating, template snapshot
  lifecycle, no parallel UI logic, and M0–M6 regression parity.
- **T175:** Run `make check`, `make test-hermetic` (zero provider credentials),
  and `make docker`. Perform a container smoke check verifying non-root
  `10001:10001`, Python 3.13, no Node build stage, `/health` `200`, `/admin`
  offline static-shell asset serving, CSP headers, content-free HTML routes,
  unauthenticated `/admin/v1/*` `401`, authenticated read + preview `200`, and
  `America/Los_Angeles` resolution via bundled `tzdata`. Record exact results.
- **T176:** Open/verify PRs with complete metadata per `AGENTS.md`: base branch
  set to milestone integration branch `M7` (never `main`), title/body with
  summary and verification, matching milestone `M7` (#8), labels (`type:task`,
  `milestone:M7`, area/effort), and project-board status; read back PR metadata
  (`gh pr view <n> --json ...`) to verify nothing is null. Write the M7 milestone
  report distinguishing three separate states: work merged to `M7`, `M7` merged
  to `main` via integration PR, and milestone #8 closed — never report the
  milestone complete while the integration PR is still open or `compare/main...M7`
  shows `ahead_by > 0`. Record any carried items (e.g., OpenRouter/Z.ai live
  validation if still draft) and close child issues/epic only after verified
  evidence exists.

**Batch 5 stop condition:** all gates green, smoke check verified, scenario
traceability complete, and integration state reported honestly.

**Batch 5 outcome (recorded 2026-12-30):**

- `make check` green (ruff, `ruff format --check`, `mypy --strict src/`,
  1,146 tests, markdownlint); all seven CI jobs green on PR #131.
- `make test-hermetic` green with all provider credentials unset:
  1,146 passed. The suite needs no provider credential and contacts no
  external provider (Scenario 13).
- `make docker` green: image runs as `10001:10001`, healthcheck present,
  runtime is Python 3.13, and the Dockerfile has no Node stage.
- Container smoke check (image `free-router:local`, dummy Google credential
  and admin token): `/health` returned `200`; `GET /admin` returned `200`
  with a `Content-Security-Policy` of `default-src 'self'` and only local
  `/admin/static/*` asset references; unauthenticated
  `GET /admin/v1/providers` returned `401`; authenticated
  `GET /admin/v1/providers` returned `200`; authenticated
  `POST /admin/v1/routing/preview` with `requirements.input_tokens: 100`
  returned `200` with `selected: google/gemini-3.5-flash-lite` and
  `routing_enabled: true`; the container process ran as uid `10001`; and
  `zoneinfo.ZoneInfo("America/Los_Angeles")` resolved inside the container
  (UTC offset −08:00 for 2026-11-01 20:00 UTC, i.e. PST after fall-back).
- Scenario 15 snapshot-stability manual probe: a synthetic `acme` template
  in `ROUTER_TEMPLATES_DIR` was registered (snapshot base URL
  `https://api.acme-original.test`), the catalog file was then edited to
  `https://api.acme-edited.test`, and after a restart against the same
  database the registered provider still resolved the original snapshot
  base URL, still disabled, with `origin: template`.

**Scenario traceability (T174):**

| Scenario | Evidence |
| :--- | :--- |
| 1. Content-free shell | `test_ui_shell_is_content_free_and_has_security_headers`, `test_ui_routes_module_has_no_backend_imports`, `test_admin_catchall_shell_and_json_api_404`, `test_missing_token_rejected_on_every_admin_route`; Batch 5 container smoke (`/admin` 200, CSP `default-src 'self'`) |
| 2. Browser bearer auth, `401` reset | `test_ui_required_controls_and_auth_reset_clear_operational_state`, `test_templates_and_js_security_and_no_external_urls` (`sessionStorage` used, `localStorage` absent), `test_invalid_or_non_bearer_auth_rejected_without_echo`, `test_unauthenticated_auth_failure_is_audited_content_free` |
| 3. Key management without leaks | `test_provider_key_lifecycle_rotates_revision_and_never_leaks`, `test_model_validation_errors_do_not_echo_payload_secrets`, `test_rejected_mutations_are_single_content_free_audit_rows` |
| 4. Optimistic concurrency in UI | `test_stale_revision_returns_409_across_all_mutation_classes`, `test_provider_key_mutations_reject_stale_revision`; UI `409` conflict banner with refresh action in `ui/static/app.js` |
| 5. Preview parity | `test_routing_preview_read_only_and_exclusions`, `test_routing_preview_matches_dispatch_capacity_gates`, `test_routing_preview_respects_context_breaker_and_validates_nested_input`, `test_routing_preview_unconfigured_returns_422` |
| 6. Decision Explorer | `test_decisions_list_detail_filters_and_legacy`, `test_request_id_validation_and_normalization`, `test_statistics_are_aggregate_only_and_never_expose_content` |
| 7. Legacy decision rows | `test_decisions_list_detail_filters_and_legacy` (legacy rows, `legacy: true`, null fields), `test_decisions_tolerate_malformed_and_non_object_json` |
| 8. Analytics windows | `test_stats_window_empty_and_populated`, `test_stats_all_7d_30d_windows_and_invalid_window` |
| 9. Config-only onboarding | `test_template_catalog_registration_and_health_gate_lifecycle`, `test_openai_compat_unary_and_streaming_and_errors`, `test_openai_compat_vision_tool_history_and_quirks`, `test_openai_compat_malformed_responses_and_list_models`; registering a synthetic provider needs no new adapter class and no `core/routing.py` edit |
| 10. Compliance invariants | `test_template_rejects_secrets_env_override_and_key_cap`, `test_conservative_pacing_floor_enforced_in_code`, `test_pacer_spaces_requests_per_provider_independently`, `test_an_unrecognised_provider_gets_the_conservative_cap`, `test_key_cap_rejects_third_google_alias_and_audits` |
| 11. Wall-clock DST reset | `test_wall_clock_reset_and_persistence_across_boundary`, `test_fall_back_25h_day_prune_retains_live_bucket_entries`, `test_dst_spring_forward_23h_and_fall_back_25h_buckets`, `test_import_windows_discards_mismatched_reset_at`, `test_reconfigure_changes_identity_on_timezone_change`; Batch 5 container `tzdata` check |
| 12. Health check and gate | `test_template_catalog_registration_and_health_gate_lifecycle`, `test_health_check_pass_invalidation_and_disabled_key` (pass invalidation on re-register and key create/rotate/disable/delete; disabled key fails `credentials_present`) |
| 13. Templates ship disabled, hermetic CI | `test_packaged_catalog_contains_all_seven_templates`, `test_shipped_config_declares_no_secret`, `test_shipped_config_requires_only_managed_credentials`; `make test-hermetic` (1,146 passed, 2026-12-30) |
| 14. Single container, no Node/CDNs | `test_dockerfile_has_no_node_stage`, `test_vendored_htmx_checksum_matches_vendor_md`, `test_templates_and_js_security_and_no_external_urls`; Batch 5 `make docker` + container smoke |
| 15. Snapshot and lifecycle | `test_template_catalog_registration_and_health_gate_lifecycle` (starts disabled, no auto-created models/keys, `409 provider_enabled`, no provider delete endpoint → `405`, model override deletable), `test_restart_restores_managed_keys_configuration_and_audit`; Batch 5 manual catalog-edit/restart probe above |

**Milestone Report (M7 — Extensible Provider Platform & Web UI):**

- **Scope and non-goals:** delivered the content-free Web Management
  Dashboard UI over the Admin API (keys, quotas, routing preview, decision
  explorer, audit), the declarative provider-template catalog with
  snapshot registration lifecycle, the generic `OpenAICompatibleAdapter`
  with code-enforced conservative pacing, config-driven wall-clock quota
  resets, and the staged health-check runner gating enablement of disabled
  providers. Explicit non-goals preserved: no public SaaS billing UI, no
  fine-tuning hosting, no provider delete endpoint, no secrets or key-cap
  overrides in templates, and no code-driven quota plugin interface.
  Strict `$0`, privacy-by-default, bounded `request_id`, and M0–M6
  regression parity hold (full suite green, §5.1/§8 safeguards).
- **Operational limitations:** health-check passes are process-local by
  design (a restart clears them and a disabled provider must be re-checked
  before re-enablement); provider state remains local SQLite with a
  single-writer volume (carried from M6); candidate template capabilities
  stay `assumed` and quotas `placeholder` until measured.
- **Carried items:** OpenRouter and Z.ai remain `draft` templates pending
  live free-tier validation and TOS review (T172 recorded Groq as
  `validated`; Cerebras and SambaNova live attempts returned `402`/`401`
  and remain `draft`). One low-severity residual from the PR #131 review
  is carried as a follow-up candidate: when `model_id` is set, health-check
  `key_alias` validation accepts aliases declared on other models of the
  same provider (or any matching provider env var) while credential
  resolution only searches the selected model's pool, so such a check
  reports `credentials_missing` instead of `404 key_not_found`. A related
  minor note: the no-model environment fallback reads `os.environ`
  directly, so a key present only in `.env` is not seen by a no-model
  health check.
- **Integration & close-out states (kept separate):**
  1. *Work merged to `M7`:* Batches 0–4 merged to `M7` (Batch 0 via PR
     #129, Batch 2/Web UI via PR #130, Batches 3–4/provider platform via
     PR #131, merge commit `dc90cb2`); Batch 5 (this verification and
     report) lands via its own PR targeting `M7`.
  2. *`M7` merged to `main`:* **Not yet merged** at the time of writing
     (`compare/main...M7` reports `ahead_by: 9`); the integration PR from
     `M7` to `main` opens after Batch 5 lands on `M7`.
  3. *Milestone closed:* **Not yet closed**; milestone #8 closes only
     after the integration PR merges and `compare/main...M7` reports
     `ahead_by: 0`, with epic #31 closed at the same time.

## Planned Exit-Criteria Mapping

| M7 exit criterion | Source | Planned tasks | Evidence to record |
| :--- | :--- | :--- | :--- |
| Web UI provides complete visual management of keys, quotas, health, and routing policies | Epic #31, #32, ROADMAP M7 | T160–T165 | UI & Admin API tests, container smoke check |
| Explainable routing decision explorer inspects why models were chosen and excluded | Epic #31, #32, ROADMAP §9 | T156–T157, T159, T164 | decision explorer API/UI tests, legacy-row test |
| No parallel administrative or routing logic in UI | #41, ROADMAP §9, ADR-0018 | T158, T160, T163, T165 | preview parity test, static review of `app.js` |
| Streamlined provider onboarding via declarative config templates (<30 min for OpenAI-compatible) | Epic #31, #33, #41, ADR-0019 | T167–T169, T173 | synthetic template-only test, adapter guide |
| Health check runner validates connectivity, auth, streaming, tools, and quota limits before enabling | Epic #31, #33, #41 | T170 | staged runner unit/API tests, enablement gate tests |
| Config-driven provider quota/reset configuration (no code plugins) | #41, ADR-0019 | T166 | DST live/prune/restore tests, container `tzdata` smoke test |
| Candidate templates for Groq, Cerebras, SambaNova, OpenRouter, Z.ai; TOS checklists; live validation for Groq/Cerebras/SambaNova | #33, ROADMAP §2 Principle 8 | T171–T172 | template validation tests, `docs/providers/*.md`, live evidence |
| Single-container deployment without Node/CDNs; hermetic CI green | #32, CONSTITUTION §3.2, CI | T160, T165, T175 | `make check`, `make test-hermetic`, `make docker`, smoke check |

## Acceptance Traceability

### Issue #41 acceptance criteria & tasks

| #41 item | Spec / plan / task |
| :--- | :--- |
| UI screens mapped to Admin API with no parallel UI logic | `plan.md` § UI Screen Mapping; ADR-0018; T153, T158, T163 |
| Provider template schema onboards OpenAI-compatible provider via config alone | `spec.md` §§ 5–5.1; `plan.md` § Provider Platform; ADR-0019; T167–T169 |
| Health check runner validates provider before enabling in active pool | `spec.md` § 8; T170 |
| Per-provider documentation / TOS checklist (8 items, Principle 8) | `spec.md` § 7; T171–T173 |
| Provider-specific quota/reset configuration surface | `spec.md` § 6; ADR-0019; T166 |
| Routing decision explorer and explainable routing view | `spec.md` §§ 3–4; T156–T157, T164 |
| Guided onboarding target workflow (long-term convenience) | `spec.md` § 10; T173 |
| Non-goals confirmed (no SaaS billing UI, no fine-tuning hosting, etc.) | `spec.md` § Explicit Non-Goals; T155 |
| `specs/<folder>/spec.md`, `plan.md`, `tasks.md` filled out | `specs/009-extensible-provider-platform/`; T153 |

### Issue #32 tasks & acceptance criteria

| #32 item | Spec / task |
| :--- | :--- |
| Dashboard overview (active providers, quota gauges, request rates) | `spec.md` §§ 3–4; T157, T161 |
| Key Management screen (add/remove/rotate modals, status indicators) | `spec.md` § 3; T162 |
| Routing Policy Editor (weight sliders, simulated ranking preview) | `spec.md` §§ 3–4; T158, T163 |
| Explainable Routing Decision Explorer (scores + rejection reasons, search) | `spec.md` §§ 3–4; T156–T157, T164 |
| Single-container packaging served by FastAPI static assets at `/admin` | `spec.md` § 2; `plan.md` § Packaging; ADR-0018; T160, T165, T175 |

### Issue #33 tasks & acceptance criteria

| #33 item | Spec / task |
| :--- | :--- |
| Declarative `ProviderTemplate` specification + registration snapshot lifecycle | `spec.md` §§ 5–5.1; ADR-0019; T167–T169 |
| Automated health check runner (credentials, streaming, tools) + gating | `spec.md` § 8; T170 |
| Pre-configured templates for Groq, Cerebras, SambaNova, OpenRouter, Z.ai | `spec.md` § 9; T171 |
| Live free-tier validation for Groq, Cerebras, SambaNova | `spec.md` § 9; T172 |
| Developer guide for third-party provider adapters | T173 |

## Risk / Stop Gates

- **Design gate:** Batch 0 (`#41`) must be reviewed (including recorded
  decisions C1–C11 in `spec.md`) and merged before Batch 1 implementation starts.
- **No parallel logic gate:** Batch 2 Policy Editor preview must call
  `POST /admin/v1/routing/preview`; reject any client-side JS scoring logic.
  `/admin` HTML routes must remain content-free shell/skeletons with no SQLite/
  `AdminService` reads and no server-rendered data fragments; `/admin/v1/*`
  returns JSON only.
- **Compliance & secret gate:** templates may never contain secrets, env-var
  names, or `key_cap` overrides; unlisted providers remain capped at `2` keys;
  `unknown`/`prohibited` providers enforce the code-owned conservative pacing
  floor regardless of template `min_request_interval_ms`.
- **Health gating gate:** a disabled/new provider cannot be enabled without a
  current-process `gating_eligible` health pass; already-enabled M6 providers
  stay enabled; no bypass flag; health checks never auto-enable.
- **Hermetic CI gate:** candidate templates ship disabled outside `config.yaml`;
  live checks in T172 are manual and never run in CI.
- **Honest provenance gate:** OpenRouter and Z.ai remain `draft` / unverified
  until real TOS evaluation and credentials exist; never fabricate validation;
  use `assumed`/`placeholder` vocabularies separately per enum.
- **Milestone integration gate:** batch PRs target the `M7` integration branch
  with complete metadata (milestone, labels, project board) verified by readback
  per `AGENTS.md`; milestone close-out requires the integration PR from `M7` to
  `main` to be merged and verified with `compare/main...M7` showing
  `ahead_by == 0` before reporting the milestone complete.
