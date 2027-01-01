# Task Breakdown: M8 Decision-Model Advisory Routing

**Feature ID:** `008-decision-model-advisory-routing`
**Planning issue:** #122
**Companion documents:** `spec.md` (behavioral contract), `plan.md` (approach)
**Design ADRs:** ADR-0016 (advisory decision signals and bounded scoring),
ADR-0017 (isolated decision-model utility resource, privacy and $0 controls)

Task numbers continue from M6's T130, with Batch 0 covering the design tasks
T131–T133. Implementation batches correspond to the M8 child issues (#123–#126)
and close out under epic #121; open each child issue as its batch starts.

## Ordering Rationale

```text
Batch 0  design, decision record and ADRs (#122)
              │
              ▼
Batch 1  provider contract verification + client + isolated utility resource (#123)
              │
              ▼
Batch 2  input minimization + hash/TTL cache + per-client disable + privacy guide (#124)
              │
              ▼
Batch 3  pure routing boundary + bounded scoring + policy + shadow + explainability (#125)
              │
              ▼
Batch 4  shadow evaluation, promotion decision, deployment/docs and milestone verification (#126)
```

The provider contract and free-tier figures are unverified until T136 retrieves
and records them from Google's own documentation. No Google client or default
quota value may be implemented from the roadmap's third-party background figures.
The isolated utility resource, dedicated credentials and privacy controls land
before any routing influence exists. Scoring integration preserves the existing
M4/M5 pipeline as the default and leaves active influence disabled until Batch 4
records promotion evidence. The decision model is never a chat adapter, never a
`/v1/models` entry and never an eligibility input.

## Batch 0: Milestone Design (planning, no code)

**Maps to GitHub Issue:** `#122 [M8] Milestone Planning & Decision-Model Advisory
Routing Design`

Boxes are checked when the design PR is merged, not when the drafts are written.

- [ ] **T131: Author the M8 specification, implementation plan, task breakdown and
  ADRs.** Record the opt-in advisory stage, dedicated decision-model client and
  utility resource, versioned question set, minimized input/cache/disable privacy
  controls, bounded cost-aware scoring and selection policy, shadow mode,
  explainability, failure isolation, Gemini Decision 2 primary with Gemini
  Decision 1 quota-exhaustion fallback, strict $0 enforcement and promotion criteria.
  ADR-0016 records advisory decision signals, bounded scoring and the default
  `cheapest_adequate` policy; ADR-0017 records the isolated utility resource,
  dedicated credentials, privacy and fail-closed $0 controls.
- [ ] **T132: Resolve the open M8 design questions with recorded decisions.**
  Reconcile M8 shadow mode with ADR-0013's rejection of live shadow chat-policy
  experiments; define per-client disable on a trusted-plane header without client
  authentication; define concrete promotion criteria and evidence; define
  dedicated credential naming, project-scoped accounting, non-free-tier latch and
  fail-closed behavior; mark exploratory rubric scoring and all other non-goals as
  outside M8; record that Gemini Decision 2 and Decision 1 preview facts
  (including per-model vs shared per-project quota scope) must be verified by
  T136 before implementation.
- [ ] **T133: Verify design traceability and stop for design review.** Confirm
  every #122 acceptance criterion maps to `spec.md`, `plan.md` and this breakdown;
  every M8 roadmap deliverable, exit criterion and open design question has a
  recorded answer; routing invariants and strict $0 remain unchanged; the shipped
  default remains without an `advisory` block. **STOP for design review before
  Batch 1 adds any production code or credentials.**

**Verification & Stop:**

1. Every #122 acceptance criterion maps to the spec, plan and task mapping below.
2. All material open design questions are answered in the spec, plan or ADRs with
   no silent assumptions; unverified provider facts are explicitly gated by T136.
3. Confirmed defaults: stage absent = M4/M5/M6 parity; mode default `shadow`;
   `selection_policy` default `cheapest_adequate` (cheapest model that will
   adequately complete the request; amended ROADMAP §3.9 / CONSTITUTION §2.4);
   `quality_first` explicit opt-in; `max_weight_adjustment` bounded to
   `[0, 0.5]`; relative quota/token cost via `routing.cost`/`weights.cost` under
   `cheapest_adequate`; no paid fallback or automatic promotion; decision-model
   chain primary `gemini-decision-2` with quota-exhaustion-only fallback
   `gemini-decision-1` (one attempt, same dedicated credentials, verified
   per-model/shared quota scope); exploratory rubric scoring out of scope.
4. ADR-0016, ADR-0017 and `specs/008-decision-model-advisory-routing/` are present
   and markdown-lint clean.
5. No routing code is changed in Batch 0.

---

## Batch 1: Decision-Model Client and Isolated Utility Resource

**Maps to GitHub Issue:** `#123 [M8] Decision-Model Client & Isolated Utility
Resource`

**Depends on:** Batch 0 design review.

- **T134:** Add optional `advisory` configuration models in
  `core/config.py` (strict, frozen, `extra="forbid"`) with presence-based opt-in:
  provider, primary model id (`gemini-decision-2` in the Google example),
  optional `fallback_model` (`gemini-decision-1`) with paired `fallback_quota`
  (exactly one of the pair set fails validation), `key_aliases` default
  `["primary"]`, mode default `shadow`,
  `selection_policy` default `cheapest_adequate` (`quality_first` explicit
  opt-in), required non-empty quota dimensions, versioned question set,
  `max_input_chars`, `max_system_chars`, cache TTL/entries, timeout,
  `max_weight_adjustment`, `near_tie_margin`, breaker settings and
  `disabled_clients`. Add optional `weights.cost` and model `routing.cost`
  (positive relative free-tier quota/token cost prior, lower = cheaper, not a
  dollar price); under `cheapest_adequate` require positive `weights.cost` and
  declared cost on every `model = free` candidate, while `quality_first` ignores
  cost and absent advisory leaves baseline scoring/config unchanged. Validate
  aliases with the existing identifier rules and provider key cap (Google max 2),
  unique question ids/options, bounded prompt/option lengths, ranges and all
  required fields. Absent block validates and constructs nothing; present invalid
  block fails startup closed. Validate question-set v1 canonical ids/options
  (`task_type`, `difficulty`, `deep_reasoning_needed`) and the deterministic
  mapping version.
- **T135:** Add dedicated advisory credential resolution. Derive names as
  `ROUTER_ADVISORY_<PROVIDER>_KEY_<ALIAS>` (for example
  `ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY`), never configurable, never sourced from
  `config.yaml`, chat key variables, `KeyManager` or the managed secret store and
  with no fallback between aliases. Require every declared alias at startup when
  the block is present; keep `SecretStr`/no-echo representations; report only
  alias and variable on missing/malformed credentials. Test absent block needs no
  credential, missing dedicated credential fails startup, only-chat-key does not
  satisfy it, over-cap aliases and malformed aliases fail, and sentinel material
  is absent from dumps/logs/errors.
- **T136:** **Verify the provider contract before writing provider-specific code.**
  *Recorded 2026-12-31 against Google's official Gemini API documentation at the canonical URLs below:*

  | Field | Recorded Value | Retrieval Date, Canonical URL & Notes |
  | :--- | :--- | :--- |
  | Endpoint | `POST https://generativelanguage.googleapis.com/v1beta/decisions` | `2026-12-31` — <https://ai.google.dev/api/decisions> |
  | Auth | `x-goog-api-key: <api_key>` header | `2026-12-31` — <https://ai.google.dev/api/decisions> |
  | Models | `gemini-decision-2` (primary), `gemini-decision-1` (fallback) | `2026-12-31` — <https://ai.google.dev/gemini-api/docs/decisions>, <https://ai.google.dev/gemini-api/docs/models/gemini-decision-2>, <https://ai.google.dev/gemini-api/docs/models/gemini-decision-1> |
  | Request schema | `{"model": str, "input": str \| list, "questions": {id: {"type": "choice"\|"noul"\|"score", "instructions": str, "criteria": {opt: desc}}}}` | `2026-12-31` — <https://ai.google.dev/api/decisions>, <https://ai.google.dev/gemini-api/docs/decisions>. Bounds: **1–1,000 questions** per call; **2–255 options** per `choice` question; option keys up to **128 characters** with no leading/trailing whitespace, control characters, or non-ASCII spaces |
  | Response schema | `{"answers": {id: {"type": "choice", "choice": str, "probabilities": {opt: float}, "confidence": float}}, "usage": {"total_input_tokens": int, ...}}` | `2026-12-31` — <https://ai.google.dev/api/decisions>. `ChoiceAnswer` requires `type` and `choice`; `confidence` equals `p_max` (winning choice probability). **Known contract deviation:** `CreateDecisionResponse` omits a top-level `model` field; client falls back to `request.model` when absent and validates `model` if present |
  | Pricing | `$0.10 / 1M` input tokens, `$0.00` output tokens; Free Tier `$0` | `2026-12-31` — <https://ai.google.dev/gemini-api/docs/pricing>: *"Each request bills shared input tokens once... generates zero output tokens"* |
  | Free-tier limits | `200 RPM`, `50,000 TPM`, `10,000 RPD` | `2026-12-31` — <https://ai.google.dev/gemini-api/docs/rate-limits>. Matches roadmap background figures |
  | Latency vs. roadmap | **Unverified** against official Decisions guide, API reference, or model page (roadmap background figure: `150–250 ms`) | `2026-12-31` — Removed prior unverified `120–170 ms` claim; no latency figure is hardcoded |
  | Preview / availability | Served on `v1beta`; preview schemas and quotas remain subject to change; thresholds require recalibration between Decision 1 and Decision 2 | `2026-12-31` — <https://ai.google.dev/gemini-api/docs/decisions> |
  | Timeout & error behavior | HTTP `429` (`RESOURCE_EXHAUSTED`, optional `Retry-After` / `google.rpc.RetryInfo`) for quota exhaustion; HTTP `400` for invalid requests / safety-filter rejections; `401`/`403` for auth; `5xx` for server faults | `2026-12-31` — <https://ai.google.dev/api/decisions>. Only typed HTTP `429` triggers quota fallback; `400` (including schema/safety refusals), timeouts, `401`/`403`, and `5xx` never fall back |
  | Quota scope | Enforced **per project** (not per API key). Per-model vs. shared-across-Decision-2/1 bucket separation is **not definitively confirmed** | `2026-12-31` — <https://ai.google.dev/gemini-api/docs/rate-limits>: *"Rate limits are applied per project, not per API key."* **Fail-closed:** `AdvisoryUtilityResource` defaults `fallback_enabled=False` and supports explicit `shared_dimensions` combined accounting |
  | Data-use terms | Free-tier content may be used by Google to improve its products | `2026-12-31` — <https://ai.google.dev/gemini-api/docs/terms> (recorded for T142 operator/privacy guide) |
  | Non-free-tier indicator | **Not present** in `CreateDecisionResponse` | `2026-12-31` — <https://ai.google.dev/api/decisions>. Dedicated no-billing Google project is the primary `$0` guarantee; runtime latch triggers on `DecisionNonFreeTierError` or `tier_hint="non_free"` as best-effort defense in depth |

  *Accepted gaps (operator decision, option A, 2026-12-31):* quota scope for the fallback cannot be established from Google's documentation, so fallback stays disabled by default (fail-closed, per the gate below); the roadmap latency figure remains unverified and is not used as a default; and because Google's official `CreateDecisionResponse` schema omits a top-level `model` field, T137's literal "provider-reported model id" requirement is met by recording `request.model` when `model` is absent and validating it strictly whenever present.

  Retrieve Google's own Gemini Decisions API documentation for both
  `gemini-decision-2` (primary) and `gemini-decision-1` (quota fallback) in
  preview and record in implementation evidence (in this file and the operator
  guide) the exact endpoint/auth, request schema, response schema, model
  identifiers, timeout/error behavior (including the typed quota/rate-limit error
  that triggers fallback), pricing/free-tier limits (request/token/day windows and
  whether limits are per-model or shared per project — shared dimensions are
  enforced on combined consumption and create no extra fallback capacity),
  preview throttling/availability notes and data-use terms, each with source URL
  and retrieval date. Compare against roadmap background figures (150–250 ms
  latency, 200 RPM, 50,000 TPM, 10,000 RPD, free-tier content use) and do not
  treat any unverified figure as a default. Record the verified quota dimensions
  and window types used by configuration/tests for primary and fallback. If
  Google documentation is insufficient to establish a required fact — including
  quota scope for the fallback — record that gap and fail closed (fallback
  disabled) rather than guessing.
- **T137:** Add the provider-agnostic `DecisionModelClient` protocol with typed
  request/response records and safe typed failures, plus the initial Google
  Decisions implementation using the verified T136 contract. Send all questions in
  the configured set in a single call sharing one input to the requested model;
  set a per-call timeout; no automatic retry. Primary quota exhaustion (local
  gate or typed quota/rate-limit error) allows exactly one fallback-model call
  with the same input/questions; timeouts, non-quota errors, invalid responses,
  auth failures and tier indications make no fallback attempt. Validate response:
  every configured question present with finite non-negative probabilities that
  normalize to a positive total, confidence in `[0, 1]`, and a usable model
  id (provider-reported where the wire schema provides one; for Google, the
  requested model when `model` is absent, per the accepted T136 deviation);
  map missing/malformed/out-of-range/inconsistent
  responses to `invalid_response` without including provider bodies. Tests use a
  fake HTTP transport only (no live call/credential) and cover request shape,
  full response parsing, invalid responses, timeout, no-retry behavior, and
  quota-triggered fallback vs non-quota no-fallback.
- **T138:** Build the isolated `AdvisoryUtilityResource` and strict $0 controls:
  dedicated key pool with LRU selection and per-credential suspension, no secrets
  cached in logs/state and no chat `KeyManager`/`SecretStore` use; an independent
  quota tracker keyed to the dedicated project/model (`("advisory",
  "<provider>:<model>")` reserved namespace), not aliases, with dimensions from
  `advisory.quota`/`advisory.fallback_quota` required to be `published`/`measured`
  (reject `placeholder`) and provider-verified shared dimensions enforced on
  combined primary+fallback consumption; restore/flush usage through the existing
  `quota_windows` persistence under the reserved namespace, filtered out of chat
  quota restore; independent process-local cooldown and simple breaker; no
  per-request retry (single quota-fallback attempt only); non-free-tier indication
  latches stage disabled (primary and fallback) without paid fallback. Test
  multiple aliases share one quota bucket per model and add no capacity, shared-limit
  combined accounting, quota restore across restart, cooldown/breaker behavior,
  tier latch skips future calls, decision models never appear in `/v1/models` or
  chat resolution, and no credential/response body leaks. Record verified T136
  facts in this task before closing Batch 1.

**Batch 1 stop condition:** the provider contract is verified and recorded for
both chain models (including quota scope); an optional configured stage can
resolve dedicated credentials, make one validated decision-model call through a
fake transport (plus exactly one fallback call on primary quota exhaustion), and
skip fail-closed through an isolated utility resource. No routing behaviour
changes and no live call or provider credential is required by the suite.

---

## Batch 2: Input Minimization, Caching and Per-Client Privacy Controls

**Maps to GitHub Issue:** `#124 [M8] Input Minimization, Caching & Per-Client
Privacy Controls`

**Depends on:** Batch 1 utility resource and configuration.

- **T139:** Implement deterministic input minimization from the normalized
  request. Extract only the latest `role = "user"` message's text (string content
  or text parts) plus at most `max_system_chars` from the start of concatenated
  system-role text; structure the extractor so earlier messages, assistant/tool
  calls, `role = "tool"`/tool outputs, tool declarations, `tool_choice`,
  `response_format`, file/attachment/image/audio/non-text parts and unknown part
  types are not passed into the excerpt builder. Trim/validate whitespace so
  empty/only-non-text user turns skip with `no_user_text`; if total excerpt
  exceeds `max_input_chars`, skip with `input_too_large` and make no call (no
  silent truncation). Test string/part arrays, multi-turn conversations, system
  cap, tool/file exclusion sentinels, missing user text and exact size-cap edge.
- **T140:** Implement the bounded process-local signal cache. Compute the cache
  key by cryptographic hash over canonicalized excerpt, question-set version and
  question content, and decision provider/model; store only validated numeric
  signals/model metadata/timestamps, never excerpt text. Enforce
  `cache_ttl_seconds` via monotonic/wall handling that cannot be extended by clock
  moves, bound entries by `cache_max_entries` with deterministic eviction of
  expired then oldest entries, and mark hits/misses. Test identical input hits,
  changed excerpt/question-set/provider/model misses, TTL expiry, capacity
  eviction, no raw excerpt stored, and an unchanged latest-user agentic tool loop
  reusing one call without a second outbound request. Test cache state is
  process-local and unaffected by admin snapshot publication.
- **T141:** Implement per-client disable from `X-Router-Client-Id`. Validate and
  bound the identifier; exact case-sensitive match against
  `advisory.disabled_clients`; absent, empty or malformed header maps to
  `unidentified`, which can also be disabled. Check it before extraction, cache
  lookup, quota/circuit interaction or any call in both `shadow` and `active`
  modes; skip with `client_disabled` and baseline routing. Do not persist the id or
  grant it authority; log at most the bounded id and safe reason. Test exact/
  disabled/unknown ids, case sensitivity, absent/malformed/oversized values,
  `unidentified` disable, both modes, and no extraction/cache/call on disable.
- **T142:** Write `docs/M8_ADVISORY_ROUTING_AND_PRIVACY.md` (and any necessary
  pointer from existing deployment docs without changing ROADMAP/CONSTITUTION) and
  test the privacy boundary. Document opt-in/off-by-default behavior, third-party
  excerpt exposure even when chat routes elsewhere, provider free-tier data-use
  terms from T136, structural exclusions, size caps/skips, TTL cache and tool-loop
  reuse, per-client disable and its trusted-plane spoofability limitation, no
  prompt/secret/provider-error logging, no payload persistence and how to disable
  the stage. Verify logs/records contain the safe fields/reasons only and no
  excerpt/secret/provider response sentinel. Explicitly state exploratory rubric
  scoring is out of scope for M8.

**Batch 2 stop condition:** only the minimized, bounded latest-user/system excerpt
can reach the decision client; oversized/missing input and disabled clients cause
no call; the cache is hash-only/bounded/TTL-aware; and operator/privacy behavior is
documented and tested.

---

## Batch 3: Bounded Advisory Scoring, Shadow Mode and Explainable Decisions

**Maps to GitHub Issue:** `#125 [M8] Bounded Advisory Scoring, Shadow Mode &
Explainable Decisions`

**Depends on:** Batch 1 utility resource and Batch 2 extraction/cache/disable.

- **T143:** Factor `core/routing.py` into pure stages without changing existing
  behavior: deterministic eligibility/filtering and baseline `ModelScore` capture,
  optional scoring adjustment, and final ranking/`Target`/`RoutingDecision`
  assembly. Keep existing `select_model`/`resolve_request` sync APIs and baseline
  results for explicit models, absent advisory and configured-but-skipped/failed
  paths. Add the async request-resolution helper in the route path that captures
  candidates/observations before awaiting the advisory runtime, invokes it at most
  once only when `model = free`, configured and more than one eligible candidate
  survives hard filters, and finalizes on the same captured inputs for unary and
  streaming requests before stream start. No advisory call on single-candidate or
  explicit-model requests. Test exact disabled/skipped parity, eligibility/
  exclusion order unchanged, single-candidate/explicit no-call, in-flight snapshot
  isolation and unary/streaming parity.
- **T144:** Implement the versioned `v1` signal-to-weight mapping and bounded
  scoring from spec § 7: normalize question probabilities, apply per-question
  confidence, compute difficulty/deep-reasoning/task biases, compute
  `effort_bias`, `quality_bias = effort_bias`, `cost_bias = -effort_bias`, apply
  `max_weight_adjustment` in `[0, 0.5]` to `quality`, `cost` (when the selected
  policy uses it), `tool_support` and `latency`, keep zero base weights zero,
  normalize effective weights and preserve the existing M4 base formula, M5
  reliability multiplier/observed-latency substitution, score clamp `[0, 1]` and
  deterministic configuration-order tie-break. Normalize the declared
  `routing.cost` prior to a cost component `1 / (1 + routing.cost)` (lower cost
  prior yields higher component). Never add/remove/alter eligible candidates or
  exclusions. Test mapping values, confidence neutralization, adjustment bounds,
  cost-component ordering (cheaper prior preferred), zero adjustment equals
  baseline, score bounds, M5 interplay and unknown/future extra questions having
  no effect in v1.
- **T145:** Implement the explicit `selection_policy` flag. Default
  `cheapest_adequate` implements the amended ROADMAP §3.9 / CONSTITUTION §2.4
  definition: cost-aware bounded scoring across all eligible candidates lets
  simple requests select the cheapest model expected to complete adequately
  (e.g. cheaper token-limit candidate over a stronger one) while demanding
  requests restore quality emphasis, with no candidate admitted/removed. Opt-in
  `quality_first` ignores the cost weight (treats it as zero) and preserves the
  earlier near-tie behavior: only candidates within `near_tie_margin` (default
  `0.02`; `0` = exact ties) of the top baseline score form the near-tie band and
  signals may select the highest adjusted score within it; candidates outside
  cannot win, and signals still inform logs. No candidate is ever admitted or
  removed under either policy; deterministic tie-break and no sticky/history state
  are preserved. Test default selection of cheaper adequate candidates across
  difficulty levels, opt-in near-tie boundary and `0` margin, explicit opt-in
  only, and no silent default change.
- **T146:** Implement `mode: shadow` semantics: run the same admission checks,
  extraction, cache, utility-resource gates and decision-model call as active,
  compute hypothetical adjusted weights/scores/winner, and record them while
  leaving actual weights, baseline scores, candidate ordering, `selected`, `Target`
  and response unchanged. Shadow still consumes only dedicated utility quota and
  never sends shadow chat traffic or changes chat routing; it remains opt-in and
  subject to all privacy/disable/quota/breaker/tier controls. Test a signal that
  would change the winner produces baseline routing with hypothetical fields set,
  no routing/history state changes, and parity with baseline outside the advisory
  record.
- **T147:** Add typed content-free advisory records and structured logging. Add
  frozen `extra="forbid"` models for questions asked/probabilities/confidence,
  safe status/skip reasons, applied flag, weight adjustments, per-eligible-model
  baseline/adjusted scores/deltas, baseline/hypothetical/actual selections,
  latency, cache hit, policy, and model-chain outcome (`model_used`,
  `quota_fallback_used`, safe fallback trigger); attach optional `advisory` to
  `RoutingDecision`
  and extend the `_ALLOWED_EXTRA_FIELDS` allowlist only for that field. Emit
  records for every evaluated/skipped `free` decision when the block is configured
  (including disabled-client/single-candidate/failure cases as applicable), and no
  advisory field/change when absent. Test applied and skipped logs, safe reason
  taxonomy, required numeric/boolean/id fields, closed schema, and sentinel
  excerpt/secret/provider-body absence in records, logs and errors. Update both
  unary/streaming routing log paths through the single record.
- **T148:** Wire the advisory runtime lifecycle into `api/main.py` and graceful
  failure handling. Construct/cache/runtime only when configured; preserve its
  cache/quota/cooldown/breaker/latch across admin snapshot publications and
  request snapshots; resolve dedicated credentials at startup; use the verified
  timeout and no retries (the single quota-fallback attempt excepted). Map
  timeout, non-quota provider/transport error and invalid response to safe skips
  with no fallback; map primary quota exhaustion to exactly one fallback attempt
  (then skip if the whole chain is exhausted); map cooldown, open breaker and
  non-free-tier latch to safe skips with baseline routing and unchanged user
  status/response, chat quota/cooldown/fallback/provider policy. Test each failure
  path end-to-end through fake transport on unary and streaming requests, proving
  stage failure never fails a user request, no chat quota is touched, no retry
  beyond the quota fallback is made, latch persists for the process, and admin
  snapshot swap does not reset advisory state.

**Batch 3 stop condition:** with the stage absent/disabled/skipped/failed, routing
is identical to M4/M5 baseline; with it active, signals only boundedly reweight
eligible candidates; with shadow, routing is baseline and hypothetical choices
are explained; logs contain content-free applied/skip reasons for every configured
`free` decision.

---

## Batch 4: Shadow Evaluation, Promotion Evidence and Milestone Verification

**Maps to GitHub Issue:** `#126 [M8] Shadow Evaluation, Promotion Evidence &
Milestone Verification`

**Depends on:** Batch 3 complete routing/privacy/isolation integration.

- **T149:** Run the shadow-mode evaluation against the promotion criteria defined
  in spec § 12 and record actual evidence in this file or a linked milestone report:
  denominator (`free` decisions with `>1` eligible candidates), calendar window,
  OpenHands/agentic and non-tool chat/extraction coverage, valid-signal/cache-hit
  rate, safe skip reasons, primary vs fallback model usage (`model_used`/
  `quota_fallback_used` counts) and configured utility quota vs verified T136
  free-tier limits, non-free-tier status, user-request failure impact, and comparison of
  hypothetical vs baseline selections/outcomes against M5 estimates and observed
  success/tool validity/retries/latency/quota conservation. Perform the spec
  § 12.1 calibration replay offline over the pre-declared `max_weight_adjustment`
  values (`0`, `0.1`, `0.2`, `0.3`, `0.4`, `0.5`) and, under `quality_first`,
  candidate `near_tie_margin` values including `0`, `0.02` and at least one wider
  value; evaluate each selection policy and workload class separately against
  relative quota/token consumption and adequacy/outcome guardrails, use a separate
  validation period/sample where available, and record candidate values,
  per-workload results, limitations and the smallest qualifying setting.
  Use real workload logs/estimates when available; if any minimum sample or M5
  estimate floor is not met, record the gap and do not claim the criterion is met.
  Calibration must make no extra decision-model calls. Never use live calls in
  automated tests and never include prompt text/credentials in the report.
- **T150:** Record the explicit promotion decision. Keep `mode: shadow` (never
  silently switch to `active`) unless the recorded T149 evidence meets every
  promotion criterion; if met, document the operator config change and basis, if
  not, state the reason and retained disabled/shadow state. Record the selected
  calibrated `max_weight_adjustment`, `selection_policy` and (under
  `quality_first`) `near_tie_margin` only when supported by the T149 evidence; if
  no value qualifies, retain the default and record that no calibrated promotion
  is claimed. Confirm no automatic promotion exists and no `selection_policy`
  default changes from `cheapest_adequate` silently. Update privacy/operator docs
  with the evaluation outcome and any carried caveats (preview contract changes,
  unverified/verified facts, optional rubric follow-on remains out of scope). Do
  not further amend ROADMAP §3.9 or the Constitution merely to claim
  implementation compliance; the 2026-12-30 policy definition is the governing
  contract.
- **T151:** Finish deployment/operator configuration documentation and checks:
  keep the shipped `config.yaml` with no `advisory` block; document the optional
  `advisory` example (with placeholders/verified T136 quota values as appropriate,
  never secrets) and dedicated env names in `.env.example`; pass optional
  `ROUTER_ADVISORY_*` variables through `docker-compose.yml` only when present so
  the default deployment stays credential-free; verify compose config and that
  absent optional credentials/block do not alter startup. Update
  `docs/M8_ADVISORY_ROUTING_AND_PRIVACY.md` with setup, dedicated no-billing
  project requirement, limits, fail-closed/latch behavior, disable/uninstall
  instructions and promotion notes. Confirm no new schema/migration is required.
- **T152:** Verify every acceptance scenario and invariant, run the project gates
  with no provider credentials, and write the milestone report. Map spec Scenarios
  1–16 to concrete tests/evidence; verify exact baseline parity, eligibility
  boundary, bounded cost-aware scoring/M5 preservation, default
  `cheapest_adequate` vs opt-in `quality_first` policy, shadow no-op,
  minimization/exclusions/caps, cache/tool-loop/TTL/no raw storage, per-client
  disable, dedicated credentials/project-scoped quota/tier latch, failure
  isolation, single-candidate/explicit no-call, content-free explainability,
  shadow evaluation/promotion, question-set versioning and offline weight
  calibration. Run `make check` and `make test-hermetic` (green with no provider
  credentials), and `make docker` if deployment/config files changed; record actual
  results. Report three separate states honestly: work merged to `M8`, `M8` merged
  to `main` (integration PR), and milestone closure; list carried items. Close
  child issues/epic only after verified evidence exists.

**Batch 4 stop condition:** shadow evidence or an explicit unmet-criteria record
exists; active mode remains disabled unless criteria are met; documentation and
credential-free default are verified; all scenarios have test/evidence mapping;
the milestone report distinguishes merged-to-`M8`, merged-to-`main`, and closed
states without claiming a state that has not happened.

**Batch 4 execution record (`2027-01-01`, branch `M8-Batch4-Verification`):**

- **T149:** Added standalone offline replay/calibration module
  `src/free_router/advisory/calibration.py` and fixture tests
  `tests/test_advisory_calibration.py`. Local state (`data/router.db`: `0`
  `telemetry_observations`, `0` `request_logs`, `0` `quota_windows`; no
  `advisory` block in `config.yaml`; no exported shadow JSONL logs) does not
  meet `spec.md` §12 criteria 1–4. Recorded honestly in
  `docs/M8_ADVISORY_ROUTING_AND_PRIVACY.md` and `docs/M8_MILESTONE_REPORT.md`.
- **T150:** Retained `mode: shadow` (active disabled),
  `selection_policy: cheapest_adequate`, and default `max_weight_adjustment: 0.2`
  / `near_tie_margin: 0.02`. No promotion or calibrated value claimed.
- **T151:** Left shipped `config.yaml` without an `advisory` block; added
  optional `ROUTER_ADVISORY_GOOGLE_KEY_*` docs/pass-through in `.env.example`
  and `docker-compose.yml`; added `ROUTER_ADVISORY_` prefix scrubbing/checks in
  `tests/conftest.py`, `Makefile` (`test-hermetic`), and
  `.github/workflows/ci.yml`; expanded `docs/M8_ADVISORY_ROUTING_AND_PRIVACY.md`
  with setup, lifecycle, calibration, and promotion sections.
- **T152:** Scenario 1–16 traceability and separate integration states recorded
  in `docs/M8_MILESTONE_REPORT.md`.

## Planned Exit-Criteria Mapping

| M8 exit criterion | Spec/ADR | Planned tasks | Evidence to record |
| :--- | :--- | :--- | :--- |
| Enabled stage uses signals only among eligible candidates, decisions explainable from structured logs | spec §§ 7, 10; ADR-0016 | T143–T147 | eligibility/parity tests, bounded scoring tests, typed log record tests |
| Disabled/unavailable stage matches M4 (and M5 when telemetry enabled) | spec §§ 1, 9, 11; ADR-0016/0017 | T143, T146, T148 | disabled parity, skip/failure isolation, shadow no-op tests |
| Shadow-mode evaluation and calibration against criteria defined at milestone start | spec §§ 12, 12.1; ADR-0016 | T149–T150 | recorded coverage, health/$0, outcome deltas, calibration grid/results and explicit promotion/calibration decision |
| Verified free-tier operation, no paid fallback, documented selection-policy choice | spec §§ 3, 8; ADR-0016/0017 | T136, T138, T145, T149 | verified source facts/date for both chain models including quota scope, quota/latch/fallback tests, default `cheapest_adequate` and opt-in `quality_first` evidence |
| Inputs minimized/bounded/cached; opt-in off by default, per-client disable, privacy docs | spec §§ 1, 5–6; ADR-0017 | T134–T135, T139–T142, T151 | extractor/cache/disable tests, default config check, privacy guide |
| Decision model never determines eligibility/quota/capability/context fit or answers chat | spec Scope/§ 2/§ 7; ADR-0017 | T137–T138, T143 | utility isolation/no `/v1/models`/no chat dispatch/eligibility tests |
| Milestone verification and honest integration state | spec § 12; SDD workflow | T152 | `make check`, `make test-hermetic`, scenario traceability, separate merge/closure states |

## Risk / Stop Gates

- **Verification gate:** T136 must complete before provider-specific client/quota
  values are written; unverified roadmap figures cannot become defaults.
- **Design gate:** Batch 0 must merge before Batch 1 production code.
- **Privacy/isolation gate:** Batch 1 and Batch 2 controls must pass before
  Batch 3 scoring/shadow is enabled.
- **Promotion gate:** active mode and any policy change (including
  `quality_first` opt-in or changing the default) require T149 evidence
  satisfying all spec § 12 criteria and the spec § 12.1 calibration procedure;
  otherwise stay shadow/disabled and record why.
- **Calibration gate:** weight magnitude, selection policy and (under
  `quality_first`) near-tie margin are selected only from recorded shadow replays
  using the pre-declared grid, separate validation evidence where available and
  the smallest qualifying value. No runtime auto-tuning or selection based only
  on classifier labels is allowed.
- **No paid path gate:** any deviation toward paid/billing/automatic upgrade is
  out of scope and must not be implemented as a fallback; stop and record if
  verified provider terms cannot satisfy strict $0.
