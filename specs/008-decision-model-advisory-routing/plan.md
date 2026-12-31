# Implementation Plan: M8 Decision-Model Advisory Routing

**Feature ID:** `008-decision-model-advisory-routing`
**Companion documents:** `spec.md` (behavioral contract), `tasks.md` (batch breakdown)
**Planning issue:** #122
**Design ADRs:** ADR-0016 (advisory decision signals and bounded scoring), ADR-0017
(isolated decision-model utility resource, privacy and $0 controls)

## Technical Approach

M8 adds an optional advisory layer **around** the existing deterministic router,
not inside its eligibility rules or its scoring formula. The base path remains
untouched: `resolve_request` still filters by capability, context fit and capacity,
scores with the operator's weights and any M5 estimates, ranks deterministically and
returns a `Target`. When the `advisory` block is absent, the route takes that exact
path with no advisory object, credential lookup, log field or outbound call.

When the block is present, routing is split into three separable stages:

```text
normalized request
        │
        ▼
deterministic eligibility + baseline score capture   (pure, existing rules)
        │
        ├── explicit model, <=1 candidate, or stage disabled/skipped ──┐
        │                                                             ▼
        └── advisory runtime (async, opt-in)                   baseline ranking
              1. per-client policy check
              2. minimized excerpt extraction + size cap
              3. hash/TTL cache lookup
              4. utility-resource gate (quota, cooldown, breaker, latch)
              5. one decision-model call for the whole question set
              6. typed signal validation and cache fill
                    │
                    ▼
        bounded weight adjustment + selection policy (pure, cost-aware)
                    │
                    ├── shadow: keep baseline ranking; record hypothetical
                    └── active: rank with adjusted weights; record actual
                              │
                              ▼
                    existing ranking, tie-break, Target and dispatch
```

The stage is invoked at most once per request, before the unary/stream choice and
before stream start. No per-chunk or per-tool-step call occurs. All decision-model
failures become safe skip reasons; none can fail the user's chat request.

### 1. Opt-in configuration and dedicated credentials

`Config` gains an optional `advisory: AdvisoryConfig | None = None`. Presence is
the only opt-in switch, matching `routing` and `telemetry`; there is no separate
enabled boolean and the shipped `config.yaml` does not contain the block.

`AdvisoryConfig` is strict (`extra="forbid"`, frozen) and validation runs only when
the block is present. It holds the provider/primary model id, an optional
`fallback_model` (Google example: primary `gemini-decision-2`, fallback
`gemini-decision-1`), `key_aliases` (default `["primary"]`), `mode` (`shadow`
default, `active` explicit), the `selection_policy` (`cheapest_adequate` default,
`quality_first` explicit opt-in), required non-placeholder quota dimensions for
the primary (`quota`) and — required iff `fallback_model` is set —
`fallback_quota` for the fallback, the versioned question set, `max_input_chars`,
`max_system_chars`, cache TTL/entry bound, timeout, `max_weight_adjustment`,
`near_tie_margin` (used only by `quality_first`), circuit-breaker values and
`disabled_clients`. Setting exactly one of `fallback_model`/`fallback_quota`
fails startup validation. The fallback requires no separate credential: it uses
the same dedicated provider aliases/project as the primary, and is attempted
only on primary quota exhaustion (spec § 3).

Enabling the block also requires cost metadata: routing weights gain an optional
`cost` weight and each `model = free` candidate gains a positive `routing.cost`
prior representing relative free-tier quota/token consumption (lower is cheaper;
never a dollar price). For `cheapest_adequate`, a positive `weights.cost` and a
declared cost for every candidate eligible for `model = free` are required and
validated at startup; invalid or missing cost metadata fails closed. The shipped
`config.yaml` has no advisory block, so existing M4/M5/M6 configurations and
scores are unchanged. `quality_first` ignores the cost weight (treats it as
zero).

Advisory credentials are resolved from environment-style variables derived from
provider and alias:

```text
ROUTER_ADVISORY_<PROVIDER>_KEY_<ALIAS>
# e.g. ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY
```

The name is derived, never configured. Resolution never consults the chat key
manager, managed key store or chat environment names (`GOOGLE_KEY_PRIMARY`), and
never falls back from one advisory alias to another. Every declared alias must
resolve when the block is present or startup fails closed naming only the alias
and variable. Alias validation reuses the existing identifier rules and provider
key cap (Google permits at most two). Key material is `SecretStr` and never enters
the model dump, logs, errors or tests' sentinels.

### 2. Decision-model client and isolated utility resource

A new `free_router.advisory` package owns the advisory stage. It is separate from
`providers/` and the chat adapter registry:

- `DecisionModelClient` is a provider-agnostic `Protocol` over typed request and
  response records, with a typed error hierarchy. It sends one question-set request
  sharing one input excerpt and returns per-question option probabilities,
  confidence and the provider-reported model id.
- The initial `google` implementation speaks to the Gemini Decisions API for
  `gemini-decision-2` (primary) and `gemini-decision-1` (fallback, used only when
  primary quota is exhausted). The provider contract, schema, pricing, rate
  limits and free-tier metadata for **both** models are **unverified roadmap
  background** until T136 retrieves them from Google's own documentation and
  records the values and retrieval date — including whether limits are per-model
  or shared per project, which decides whether fallback adds capacity or is
  disabled. No implementation task hardcodes a roadmap figure before that gate.
- The client validates the full response: every configured question answered
  exactly, option probabilities finite/non-negative/positive-normalizable,
  confidence in `[0, 1]`, and a usable reported model id. Invalid responses raise a
  typed invalid-response failure containing no provider body. Outbound calls use
  the configured timeout and no automatic request retry.

`AdvisoryUtilityResource` is a dedicated object, not a `Dispatcher` and not a chat
model/resource:

```text
AdvisoryUtilityResource
  key pool        dedicated aliases, LRU selection, per-credential suspension
  quota tracker   own accounting keyed on (project, model), not alias
  cooldown        own process-local state
  circuit breaker own consecutive-failure open/half-open/closed state
  tier latch      process-local fail-closed disabled latch
```

The utility resource's quota dimensions come only from `advisory.quota` (primary)
and `advisory.fallback_quota` (fallback) and are required to be non-empty with
`published` or `measured` provenance; `placeholder` is rejected. Additional
aliases in the same project share one quota bucket per model and add no capacity.
Fallback selection happens inside the runtime's utility-resource gate: primary
quota exhausted locally, or a typed quota/rate-limit error from the primary
call, allows exactly one fallback attempt with the same excerpt/questions;
timeouts, non-quota errors, invalid responses, auth failures and tier
indications never fall back. Per T136's verified scope, dimensions shared
between the two models are enforced on combined consumption so fallback never
double-counts a shared project limit. Quota usage is persisted through the
existing generic quota-window mechanism under a reserved internal provider
namespace (`("advisory", "<provider>:<model>")`, one bucket per decision model)
so it is restored across restarts without colliding with chat quota or requiring
a new database schema. The chat tracker filters that reserved namespace out; the
advisory tracker owns it. Cooldown and breaker state are process-local. No key
material or prompt excerpt is persisted.

A non-free-tier indication from response metadata latches the stage disabled for
the process and future requests skip before any call. The deployment contract
remains a dedicated Google project with no billing account attached and a separate
advisory API key; that is the primary $0 guarantee, with the latch as defence in
depth. There is no paid fallback.

### 3. Input minimization, caching and per-client disable

The route already normalizes the request before model resolution. The advisory
extractor receives only that normalized request plus the configured limits and
client id:

- The latest `role = "user"` message contributes its text content only. String
  content is used directly; part arrays contribute only text parts, ignoring
  images, files, attachments, audio and unknown part shapes.
- System-role text contributes at most `max_system_chars` from the start. Earlier
  turns, assistant messages, tool-call arguments, tool outputs and declarations are
  never passed to the excerpt builder. This is structural in the extracted input
  type, so a later change cannot accidentally forward them.
- Empty/whitespace-only user text skips with `no_user_text`. An excerpt exceeding
  `max_input_chars` (user plus bounded system excerpt) skips with
  `input_too_large`; it is not silently truncated.

The cache is process-local, bounded by `cache_max_entries` and TTL
`cache_ttl_seconds`, and uses an `OrderedDict`-style bounded store. Its key is a
SHA-256 hash of the canonicalized excerpt, question-set version and question
definitions, and decision provider/model. The value holds only validated numeric
signals, model metadata and timestamps; the raw excerpt is never stored. Expired
entries are misses/evicted; insertion evicts expired first, then the oldest entry.
An agentic loop whose latest user message is unchanged hits the same entry without
a call until TTL expiry or config change.

Per-client disable reads `X-Router-Client-Id` from the request at the route
boundary. A bounded, well-formed identifier is matched case-sensitively against
`disabled_clients`; absent, empty or malformed values map to `unidentified`, which
can also be disabled. The check runs before extraction, cache lookup and any call
in both modes. The id is a trusted-plane policy label, not authentication, and is
only recorded as the bounded id plus safe reason.

### 4. Pure scoring boundary and bounded adjustment

`core/routing.py` keeps its pure functions and existing sync APIs. The selection
pipeline is factored into pure helpers:

1. deterministic eligibility filtering and baseline `ModelScore` capture (existing
   capability, capacity and priors rules, in the same order and with the same
   exclusions/errors);
2. snapshot-safe advisory policy choice and, when signals are valid and mode is
   `active`, adjusted weights and scores for the same captured candidates using
   the same captured observed estimates;
3. final ranking (`(-score, config_index)`) and `RoutingDecision`/`Target`
   assembly.

The existing `select_model`/`resolve_request` remain sync and unchanged for
explicit models, disabled advisory or baseline callers. The route's async resolver
performs the same stages, awaiting the advisory runtime only between stages 1 and
2. It captures candidate identities and observations before the await so concurrent
telemetry updates cannot make the two score passes disagree.

For `v1`, signals derive bounded bias terms for the configured dimensions
(`quality`, `tool_support`, `latency`, and the relative quota/token `cost`
dimension when the selected policy uses it) using confidence-weighted
probabilities as specified in `spec.md` § 7. The cost component is
`1 / (1 + routing.cost)` so a lower cost prior yields a higher component; it is
applied only under `cheapest_adequate`. A signal never changes the M5
reliability multiplier or observed-latency substitution, alters the score
formula outside the bounded weight adjustment, or touches eligibility/exclusions.
`max_weight_adjustment` is restricted to `[0, 0.5]`; adjusted weights stay
positive where base weights are positive, normalize by their total, and final
scores clamp to `[0, 1]`. A zero adjustment factor reproduces baseline scores
exactly.

The selection policy is explicit on the config:

- default `cheapest_adequate`: signals adjust `quality` and `cost` weights in
  opposite directions (`quality_bias = effort_bias`, `cost_bias = -effort_bias`)
  across all eligible candidates, so simple requests favor the cheapest model
  expected to complete adequately while demanding requests restore quality
  emphasis. No candidate is added/removed and hard constraints/declared
  suitability still govern eligibility;
- opt-in `quality_first`: the cost weight is ignored (treated as zero) and only
  candidates whose baseline score is within `near_tie_margin` of the top
  baseline score may be reordered by adjusted score; no candidate outside that
  band can win. This preserves the earlier compatibility behavior.

Tie-breaking remains configuration order and no sticky/adaptive state is added.
The mapping is tied to the question-set version: a scoring-map change needs a
recorded decision/spec update, not just label edits.

### 5. Shadow mode, explainability and degradation

In `shadow` mode the runtime runs the same checks/extraction/cache/call and pure
calculation as active, subject to the same controls, but the actual
`RoutingDecision`, weights, scores, candidate ordering, `Target` and response are
baseline. It logs the hypothetical adjustment and winner. This is not live shadow
chat traffic and does not reopen ADR-0013: it uses only the opt-in utility
resource, spends dedicated free-tier quota and changes no chat routing or quota.

`RoutingDecision` gains an optional typed `advisory` record built from frozen,
`extra="forbid"` models. It holds mode/status, safe skip reason, question-set
version, asked questions with probabilities/confidence, whether signals applied,
weight adjustments, per-candidate baseline/adjusted scores, baseline/hypothetical/
actual selections, latency and cache-hit flag. The logging allowlist adds only the
`advisory` field; the JSON formatter's allowlist remains the privacy boundary, so
the excerpt, raw provider text, secrets and arbitrary metadata cannot be emitted.
When no block is configured, the field is absent and logs are byte-for-byte
baseline.

All runtime failure paths map to documented safe skip reasons: disabled client,
single candidate, missing/oversized text, quota exhausted, cooldown, open breaker,
timeout, provider error, invalid response, tier violation. Calls never retry
internally and never alter chat quota, cooldown, fallback, status or response.
Administrative snapshot publication swaps the immutable request snapshot but does
not reset the advisory cache, quota, breaker or latch; the advisory runtime shares
the lifecycle but is independent of managed configuration and chat-state rebuilds.

### 6. Rollout, evaluation and documentation

The stage ships only in source/documentation; the shipped `config.yaml` has no
`advisory` block, so default routing stays M4/M5/M6 baseline and CI stays
credential-free. Batch 4 runs shadow evaluation against the promotion criteria in
`spec.md` § 12, or records the missing evidence and leaves active mode disabled if
the minimum/duration/outcome evidence is unavailable. Promotion is an explicit
operator config change, never automatic.

Magnitude calibration is an explicit offline step before promotion (spec § 12.1).
The recorded shadow records are replayed across the pre-declared
`max_weight_adjustment` grid and, under `quality_first`, candidate
`near_tie_margin` values, evaluating selection policies and workload classes
separately against relative quota/token consumption and adequacy/outcome
guardrails. The operator chooses the smallest magnitude meeting the outcome and
guardrails, or records that no value qualifies and stays in `shadow`. Calibration
makes no decision-model call and spends no additional quota; no runtime
auto-tuning or learned magnitude is added.

A new operator/privacy guide (`docs/M8_ADVISORY_ROUTING_AND_PRIVACY.md`) documents
opt-in behavior, dedicated Google project/key setup, exact derived env names,
excerpt minimization/exclusions/caps, TTL cache and tool-loop reuse, per-client
disable and its trusted-plane limitation, provider free-tier data-use caveat,
logs/skip reasons, promotion criteria/evidence and how to turn the stage off.
`.env.example` and `docker-compose.yml` pass through optional advisory credential
variables without making them required for the default deployment.

## Components Affected

| Component | Change |
| :--- | :--- |
| `src/free_router/core/config.py` | Add optional `cost` routing weight and model `routing.cost` prior; add strict `AdvisoryConfig`, question-set and `selection_policy` models; derived advisory credential resolver; validate only when present; reuse alias/cap rules. |
| `src/free_router/advisory/` | **New package:** typed `DecisionModelClient` protocol/records/errors; initial Google Decisions client; input extractor; hash/TTL cache; utility resource; signal-to-weight mapping; async runtime orchestration. |
| `src/free_router/core/routing.py` | Factor deterministic selection into pure eligibility/capture, score adjustment and finalization helpers; optional `advisory` record; preserve sync APIs and baseline/default behavior. |
| `src/free_router/api/routes.py` | Capture `X-Router-Client-Id`; await optional advisory evaluation once after deterministic eligibility; apply selected policy before unary/stream branch; no change to explicit resolution or dispatch payload. |
| `src/free_router/api/main.py` | Construct attachment of the advisory runtime only when configured; startup credential resolution and clean lifecycle; keep managed snapshot publication independent. |
| `src/free_router/core/logging.py` | Add `advisory` to the explicit log allowlist; never add excerpt/prompt/response/secret fields. |
| `src/free_router/quota/tracker.py`, `quota/persistence.py` | Reuse generic quota windows under the reserved advisory namespace; filter advisory rows out of the chat tracker restore and flush the advisory tracker through the existing persistence coordinator without schema changes. |
| `src/free_router/core/telemetry.py` | Read existing estimates for candidate scoring; no new telemetry store or observation schema. |
| `config.yaml`, `.env.example`, `docker-compose.yml`, `docs/M8_ADVISORY_ROUTING_AND_PRIVACY.md` | Keep shipped config off; document/pass optional dedicated credentials; deployment/privacy/operator documentation. |
| Tests under `tests/` | Fake-transport client/unit tests, routing invariants/parity, cache/privacy/disable tests, utility resource/quota/tier tests, route unary/streaming tests and Batch 4 verification evidence. |

No new runtime dependency is planned: the existing `httpx`, `pydantic` and quota
infrastructure cover this stage. No new database table or Alembic migration is
added.

## Interfaces

The exact names are implementation guidance; the contracts and isolation rules are
binding.

```python
# core/config.py (new models alongside existing config models)


class AdvisoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: str
    model: str  # primary, e.g. "gemini-decision-2"
    fallback_model: str | None = None  # e.g. "gemini-decision-1"; quota-only fallback
    key_aliases: list[str] = ["primary"]
    mode: Literal["shadow", "active"] = "shadow"
    selection_policy: Literal["cheapest_adequate", "quality_first"] = "cheapest_adequate"
    quota: list[QuotaDimension]  # non-empty, published/measured only (primary)
    fallback_quota: list[QuotaDimension] | None = None  # required iff fallback_model set
    question_set: QuestionSet
    max_input_chars: int = 2000
    max_system_chars: int = 400
    cache_ttl_seconds: float = 300
    cache_max_entries: int = 512
    timeout_seconds: float = 1.0
    max_weight_adjustment: float = 0.2
    near_tie_margin: float = 0.02
    breaker_failure_threshold: int = 3
    breaker_cooldown_seconds: float = 30.0
    disabled_clients: list[str] = []
```

```python
# advisory/client.py


class DecisionModelClient(Protocol):
    async def evaluate(self, request: DecisionRequest) -> DecisionResponse: ...


class AdvisoryRuntime:
    async def evaluate(
        self,
        *,
        request: NormalizedRequest,
        client_id: str | None,
        candidate_models: Sequence[ModelConfig],
    ) -> AdvisoryEvaluation: ...
```

`AdvisoryEvaluation` is a content-free typed result: status/skip reason, validated
signals, cache-hit flag, latency, `model_used`, `quota_fallback_used` and whether
the fail-closed latch/breaker was affected. The client owns only the provider
HTTP translation (including selecting the requested primary/fallback model id);
the runtime owns all policy gates, cache, quota, the single quota-fallback
attempt, cooldown, breaker, latch and signal validation mapping.

```python
# core/routing.py (existing signatures preserved; new pure/async helpers)

def select_model(...) -> tuple[Target, RoutingDecision]: ...  # sync baseline path


async def resolve_request_with_advisory(
    ...,
    advisory_runtime: AdvisoryRuntime | None = None,
    client_id: str | None = None,
) -> tuple[Target, RoutingDecision | None]: ...
```

The async resolver calls the baseline sync path directly when no runtime is
configured; it never constructs or logs an advisory record in that case. When the
runtime is configured, the pure eligibility/capture step runs before the await and
the pure finalization step and `Target`/`RoutingDecision` construction run after
it. Both unary and streaming routes use the same resolver result.

## Data / Persistence Changes

No relational schema change, migration or new table is added.

- **Advisory configuration** is startup file/environment configuration only. It is
  not added to `managed_configs`, the Admin API or runtime managed snapshots.
- **Quota usage** reuses `quota_windows` under reserved `(provider, model_id)` keys
  `("advisory", "<decision-provider>:<decision-model>")` — one bucket per decision
  model in the configured chain — with each model's configured dimensions and
  window entries. Dimensions T136 verifies as shared per project are enforced on
  combined primary+fallback consumption. Chat quota rows and advisory rows are
  disjoint; the existing restore/flush coordinator handles both independent
  trackers.
- **Cooldown, circuit-breaker, latch, signal cache** are process-local in memory.
  No prompt excerpt, raw provider response, signal cache row or key material is
  persisted. Restart resets cache/cooldown/breaker/latch; quota counters restore
  from existing persisted rows where available.
- **Telemetry** reads existing M5 `(provider, model_id)` estimates only; it does
  not record decision-model calls as chat telemetry or add a request/response
  payload field.

## External Integrations

The only external integration added is the provider's decision-model API, initially
Google Gemini Decisions API for `gemini-decision-2` (primary) and
`gemini-decision-1` (quota fallback) in preview. Before coding against it, T136
checks Google's own documentation for both models' request/response shape,
authentication, model identifiers, per-model vs shared per-project free-tier
request/token/day limits, latency claims and data-use terms; it records the
verified facts and retrieval date in `tasks.md`/operator guide. The client uses
the existing HTTP client stack with
per-call timeout and no retry, and translates all provider failures into typed
safe failures. No new external service, persistence dependency, secret manager or
billing API is introduced.

## Error Handling

- **Startup/config errors:** invalid/unknown advisory keys, missing required
  quota/question dimensions, placeholder quotas, bad aliases, exceeding provider
  cap, invalid ranges or missing dedicated credential variables raise
  `ConfigError`/validation failure during startup. Malformed advisory starts fail
  closed; an absent block validates nothing and starts unchanged.
- **Runtime failures:** client timeout, non-quota transport/provider error,
  invalid or incomplete response, cooling, open breaker or tier indication skip
  only the advisory stage with no fallback attempt. Primary quota exhaustion
  (local gate or typed quota/rate-limit error) makes exactly one fallback-model
  attempt for the same request; exhaustion of the whole chain then skips the
  stage. The route proceeds with baseline M4/M5 scoring and returns the normal
  response in all cases; no new HTTP error status or response field exists.
- **Privacy:** provider response bodies, error text, prompts, excerpt text,
  credentials and raw payloads never enter logs, `advisory` records, errors or
  storage. Only typed safe skip reasons and bounded numbers/ids are emitted.
- **Unknown input/header:** malformed `X-Router-Client-Id` becomes `unidentified`;
  empty/malformed user text is `no_user_text`; oversized input skips without
  truncation; malformed signals are `invalid_response`.
- **Isolation:** an advisory failure cannot modify chat quota, cooldown, breaker,
  fallback selection, provider enablement, response shape or user status.

## Testing Strategy

### Batch 0 — design (T131–T133)

- Specification/plan/tasks/ADR cross-check against issue #122 and ROADMAP M8.
- Confirm all open design questions have recorded answers, non-goals are explicit,
  default `cheapest_adequate` policy implements the amended §3.9/CONSTITUTION
  §2.4 definition, shadow mode reconciles with ADR-0013, and the provider contract
  verification gate is T136 before implementation.
- Confirm no production code, credentials or routing changes are part of Batch 0.

### Batch 1 — client, credentials and utility resource (T134–T138)

- Config validation: absent block leaves existing configs/tests untouched; present
  block rejects unknown keys, bad aliases, over-cap aliases, empty/placeholder
  quotas, malformed/duplicate question sets and invalid ranges; startup requires
  every dedicated env credential and never resolves a chat key as a fallback;
  `cheapest_adequate` requires a positive `weights.cost` and positive
  `routing.cost` on every `model = free` candidate, while `quality_first` ignores
  cost metadata and preserves baseline behavior when cost is absent.
- Fake HTTP transport proves one call carrying all questions and one shared
  excerpt per model attempt; response parsing validates exact question coverage,
  probability normalization, confidence bounds and model id; invalid/missing/
  out-of-range responses become safe typed failures without provider text in
  them; timeout is enforced and no automatic retry occurs. Primary quota
  exhaustion (gate or typed quota/rate-limit error) makes exactly one fallback
  call with the same excerpt/questions, while timeout, non-quota errors, invalid
  responses and tier indications make none.
- Utility resource tests prove separate key pool/LRU/suspension, quota keyed to
  project/model so two aliases share one bucket per decision model, combined
  accounting for provider-verified shared dimensions, preserved
  reserved-namespace rows across restart, cooldown and breaker behavior,
  non-free-tier latch skips all later calls (primary and fallback), and no
  decision model appears in `/v1/models` or chat selection.
- Sentinel credential material never appears in config dumps, logs, exceptions,
  serialized records or test assertions of emitted records.

### Batch 2 — minimization, cache and per-client disable (T139–T142)

- Extractor tests cover string and part-array user text, bounded system excerpt,
  latest-user-only selection, and structural absence of earlier/assistant/tool
  outputs, tool declarations, file/non-text parts and response-format metadata.
- Empty/whitespace-only user text and oversized excerpts skip before any call or
  cache insert; cap boundary is exact.
- Cache tests cover hash key sensitivity to excerpt/question-set/provider/model,
  TTL expiry, bounded eviction, no raw excerpt stored, agentic tool-loop hit for
  unchanged user text, miss after user-turn change and no call on hit.
- Client-disable tests cover exact match, case sensitivity, absent/malformed id to
  `unidentified`, disabled `unidentified`, and zero extraction/cache/call in both
  shadow and active modes.
- Privacy docs review: options, third-party data use, minimization/exclusions,
  cache, trusted-plane limitation and disable behavior are documented; log
  sentinels remain absent.

### Batch 3 — bounded scoring, policy, shadow and logs (T143–T148)

- Baseline parity tests: no `advisory` block and disabled/skipped/failed stage
  produce identical `Target`, `RoutingDecision` and logs to baseline; explicit and
  single-candidate requests make no advisory call.
- Eligibility boundary tests: capability/context/quota/cooldown/provider-disabled
  exclusions are unchanged with active signals; no signal can admit an excluded
  model or alter exclusion order/detail.
- Scoring tests verify the `v1` mapping from spec § 7, cost component
  normalization (`1 / (1 + routing.cost)`), opposite quality/cost bias for
  difficulty, confidence weighting, maximum weight adjustment, normalized
  weights, score clamping, preserved M5 reliability/observed latency,
  config-order tie-breaking and exact baseline when `max_weight_adjustment == 0`.
- Policy tests prove default `cheapest_adequate` selects the cheapest adequate
  candidate across all eligible candidates (for example cheaper token-limit
  candidate over stronger one for simple requests) while restoring quality
  emphasis for demanding requests; opt-in `quality_first` ignores cost and only
  reorders within `near_tie_margin`, never outside; neither is automatic and
  neither admits/removes a candidate.
- Shadow tests prove hypothetical signals/adjustments/winner are recorded while
  actual weights/scores/ranking/selection stay baseline; no sticky state is added.
- Explainability tests verify typed closed-schema `advisory` records and allowlisted
  log output for applied and skipped paths; a sentinel excerpt/secret/raw error
  text never appears. Skip reasons are safe and stable.
- Runtime/failure tests cover timeout, non-quota provider error, invalid
  response, primary quota exhaustion with exactly one fallback attempt, whole-chain
  quota exhaustion, cooldown, breaker open and tier latch (which never falls
  back); all non-fallback paths leave response/status and chat
  quota/cooldown/fallback unchanged. Unary and streaming paths route once before
  stream start with the same decision; admin snapshot publication does not reset
  advisory cache/quota/breaker/latch.

### Batch 4 — shadow evaluation, docs and verification (T149–T152)

- Record shadow evaluation results (or the precise lack of qualifying evidence)
  against coverage, health/$0, outcome and privacy criteria in spec § 12; do not
  enable active mode unless all criteria are met and recorded.
- Perform and record the spec § 12.1 calibration replay over the pre-declared
  `max_weight_adjustment` grid (and `near_tie_margin` under `quality_first`) with
  selection-policy/workload segmentation, separate validation sample where
  available, relative quota/token consumption and adequacy/outcome guardrails,
  smallest qualifying value selection and no additional provider calls, or record
  why no value qualifies.
- Verify `.env.example`, compose pass-through, shipped `config.yaml` absence and
  operator/privacy guide. Confirm optional advisory credentials do not break the
  credential-free default deployment.
- Run `make check` and `make test-hermetic` green with no provider credentials;
  run `make docker` if container/config deployment files changed. Verify all 16
  acceptance scenarios map to tests/evidence and record actual command results.
- Produce the milestone report with separate states for work merged to `M8`, `M8`
  merged to `main`, and milestone closure, plus carried items (preview API
  verification and optional rubric follow-on if still deferred).

## Risks / Tradeoffs

- **Unverified preview API and free-tier figures.** Roadmap background numbers are
  not Google documentation; coding against guessed schema/limits could spend quota
  or be wrong. Mitigation: T136 verification gate before client/quota defaults,
  explicit recorded source/date and no hardcoded unverified figures.
- **Fallback may add no capacity.** If Gemini Decision 2 and Decision 1 share a
  per-project free-tier limit, primary exhaustion also exhausts the fallback.
  Mitigation: T136 verifies per-model vs shared scope first; shared dimensions
  are enforced on combined consumption, fallback is disabled for unverifiable
  scope, and `model_used`/`quota_fallback_used` logging shows whether fallback
  ever helps in shadow evidence.
- **Third-party prompt exposure.** Enabling the stage sends a minimized excerpt
  even if chat routes elsewhere, and free-tier content may improve the provider's
  products. Mitigation: off by default, structural extraction exclusions, cap,
  hash-only cache, per-client disable, trusted-plane documentation and no content
  logs/persistence.
- **Added routing latency.** The decision-model call sits before dispatch; a slow
  timeout can delay a request even though the failure is graceful. Mitigation:
  strict per-call timeout, no retries, cache, circuit breaker, skip on quota/
  cooldown, and shadow/active mode separation. Measure before promotion.
- **Influence can be wrong or gameable.** A classifier can misjudge task difficulty
  and reorder a correct baseline ranking; output probabilities are not truth.
  Mitigation: bounded adjustment, confidence weighting, explicit `selection_policy`
  with deterministic hard constraints and opt-in `quality_first` near-tie mode,
  no eligibility effect, versioned mapping, full explainability, explicit
  operator promotion criteria and offline magnitude calibration within the
  configured bound.
- **Calibration can overfit a small sample.** Choosing a magnitude from the same
  records used to judge success, or preferring the largest value that changes more
  winners, can select noise and make routing less predictable. Mitigation: every
  candidate setting is replayed offline over shadow records, objective and
  guardrails are declared before examining values, workload classes are evaluated
  separately, a validation period/sample is used where available, the smallest
  qualifying magnitude is chosen, and no optimality claim is made when evidence
  is insufficient.
- **Cost prior is operator-declared and static.** Relative quota/token cost comes
  from operator-configured `routing.cost` priors, not live pricing or recorded
  token usage; inaccurate priors can select a costlier-than-intended model. The
  bounded policy, shadow evidence and calibration compare observed consumption
  before promotion. `quality_first` retains the narrower near-tie behavior and
  needs its own outcome evidence if selected.
- **Trusted-plane client id is spoofable.** Without client authentication, a caller
  can set `X-Router-Client-Id`; per-client disable is a policy convenience, not an
  adversarial isolation boundary. Documented as such; client auth remains out of
  scope.
- **Process-local cache/cooldown/breaker/latch reset on restart.** Quota usage is
  persisted, but restart loses cache hits and can retry after a cooldown/tier latch;
  the dedicated no-billing project and re-check on first call remain the $0 guard.
- **Quota row sharing risk.** Reusing the generic table requires filtering advisory
  rows out of chat restore/statistics and keying by project/model; tests must prove
  chat quota cannot be consumed or overwritten by advisory usage.
- **Shadow costs dedicated quota.** Shadow mode is not free even though it changes
  no chat routing; it spends advisory free-tier quota and must respect caps and
  promotion evidence. It does not create shadow chat traffic or revisit ADR-0013.
- **Async routing boundary.** Splitting selection around an await creates a chance
  for telemetry/config concurrency to cause two-score-pass drift. Mitigation:
  capture candidates and estimates before await, pure post-processing and tests
  for in-flight snapshot consistency; baseline sync API unchanged.

## Architectural Decisions

- The stage is opt-in by presence of `advisory`, off by default, and its mode
  defaults to `shadow`; active influence is an explicit operator promotion.
- The decision model is a provider-agnostic client and isolated utility resource,
  not a chat adapter, `/v1/models` entry, eligibility input or chat responder
  (ADR-0017). Google example chain: `gemini-decision-2` primary with
  `gemini-decision-1` as quota-exhaustion-only fallback (one attempt, same
  dedicated credentials/project; never for other errors, never paid) (ADR-0017).
- Signals enter only after deterministic eligibility filtering, adjust only the
  configured weights (including relative quota/token cost when the policy uses
  it) within a configured bound, preserve M4/M5 scoring mechanics and
  tie-breaking, and can never change hard eligibility (ADR-0016).
- The default `selection_policy` is `cheapest_adequate` (cheapest model
  expected to adequately complete the request; ROADMAP §3.9 and CONSTITUTION
  §2.4 amended 2026-12-30); `quality_first` is explicit opt-in (ADR-0016).
- `max_weight_adjustment`, `selection_policy` and (under `quality_first`)
  `near_tie_margin` are calibrated offline from recorded shadow evidence before
  promotion, choosing the smallest qualifying value; no automatic tuning, learned
  magnitude or live search is added (ADR-0016, spec § 12.1).
- Shadow mode computes and logs hypothetical results without changing actual
  routing; ADR-0013's rejection of live shadow chat-policy experiments is
  preserved because this is an opt-in utility-resource call only (ADR-0016).
- Dedicated credentials are environment-only by derived name, quota is accounted
  per project and per decision model (combined for provider-verified shared
  limits), quotas require verified provenance, non-free tier latches disabled,
  and no paid fallback exists (ADR-0017).
- Inputs are minimized structurally before any call, capped/skipped, cached by
  hash with TTL and no raw excerpt stored, and disablable per trusted client id;
  all logs/records are content-free through the existing allowlist (ADR-0017).
- Every evaluated or skipped `free` decision under a configured block has a typed
  explainable record; absent block emits no new field.
- No new persistence schema, provider dependency, Admin API surface, Web UI or
  exploratory rubric scoring is introduced in M8.

## Sequencing

| Batch | Issue | Scope |
| :--- | :--- | :--- |
| 0 | #122 | Design, spec/plan/tasks and ADR-0016/ADR-0017 |
| 1 | #123 | Advisory config, dedicated credentials, verified Google contract, client and isolated utility resource |
| 2 | #124 | Input minimization, hash/TTL cache, per-client disable, privacy documentation |
| 3 | #125 | Pure routing boundary, bounded scoring, quota policy, shadow mode, explainability and failure isolation |
| 4 | #126 | Shadow evaluation against promotion criteria, deployment/privacy docs and M8 verification/report |

The dependency order is design review → verified provider contract and isolated
resource → minimized input/cache/disable → bounded scoring/shadow/logging →
evaluation and milestone verification. No routing influence is enabled before
the isolation and privacy controls exist, and no active mode is enabled before
the promotion evidence is recorded.
