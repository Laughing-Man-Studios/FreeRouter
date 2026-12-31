# M8: Decision-Model Advisory Routing

**Feature ID:** `008-decision-model-advisory-routing`
**Milestone:** M8 — Decision-Model Advisory Routing (Issue #121, milestone #9)
**Planning issue:** #122
**Design ADRs:** ADR-0016 (advisory decision signals and bounded scoring), ADR-0017 (isolated decision-model utility resource, privacy and $0 controls)

## Purpose

M8's global definition of "best" is **the cheapest model that will adequately
complete the request**, not the highest-quality model available. For example, a
relatively simple task must select Muse Ember over Gemini Neon when Muse Ember is
adequate and significantly cheaper against the configured token/quota limits.
This definition amends ROADMAP §3.9 and CONSTITUTION §2.4.

Add an optional, advisory stage to `model = free` routing in which a separate
decision model answers a small, versioned set of questions about the request
(task type, difficulty, need for deep reasoning) and its signals adjust scoring
**only among already-eligible candidates** so the default `cheapest_adequate`
policy prefers cheaper models that still meet the request's demand. Signals never
decide hard eligibility and the decision model never answers chat requests.

The stage is opt-in per deployment and off by default. When it is disabled,
skipped, or unavailable, routing is identical to the existing Milestone 4
weighted scorer (with Milestone 5 observed estimates and reliability multiplier
when telemetry is enabled; when both are disabled, exactly Milestone 4). The
stage operates within verified free-tier limits with no paid fallback.

## Scope

M8 specifies and implements an advisory stage consisting of:

- a provider-agnostic decision-model client separate from chat provider adapters,
  initially backed by Google's Gemini Decision 2 (`gemini-decision-2`) with
  Gemini Decision 1 (`gemini-decision-1`) as the quota-exhaustion fallback;
- an isolated utility resource with its own dedicated credential slots, quota
  accounting, cooldown and circuit breaker, never registered as a chat model;
- a versioned question set defined in configuration, evaluated in one call over
  one shared minimized input;
- deterministic input minimization, size-cap skipping, TTL caching and per-client
  disable controls;
- bounded, explainable adjustments to configured metric weights among eligible
  candidates, including a relative quota/token `cost` dimension, governed by an
  explicit `selection_policy` whose default `cheapest_adequate` implements the
  global "best = cheapest adequate" definition (ROADMAP §3.9; CONSTITUTION
  §2.4) and whose `quality_first` mode is explicit opt-in;
- shadow mode and a structured, content-free log record for every evaluated or
  skipped advisory decision;
- graceful degradation, fail-closed free-tier handling and promotion criteria
  with shadow-mode evaluation evidence.

The stage is configured through startup configuration (`config.yaml` and
environment variables) and is not added to the Admin API or Web UI in M8. The
request plane remains the only chat-serving interface.

## Requirements

### 1. Opt-in stage and baseline parity

The advisory stage is enabled only when an `advisory` configuration block is
present. Omitting the block means:

- no decision-model client, credential requirement, API call, cache or advisory
  runtime is constructed;
- no prompt excerpt is sent to any third party;
- `model = free` routing, logs, scores, tie-breaking, errors and explicit-model
  behavior are unchanged from the existing M4/M5/M6 baseline pipeline (the
  clarified cheapest-adequate objective applies when the stage is configured;
  the compatibility baseline remains exact when absent, skipped or failed);
- no `/v1/models` entry, Admin API response or request parameter exposes the
  decision model.

Configuring the block opts the deployment into advisory processing. Its `mode`
defaults to `shadow`; changing to `active` is an explicit operator action and
must occur only after the promotion criteria in § 12 are met.

The advisory stage runs only for router-controlled `model = free` requests after
all deterministic hard filters (capability/context fit, provider availability,
quota and cooldown capacity, priors) have produced the eligible candidate set. It
is invoked only when **more than one** eligible candidate remains. Explicit-model
requests never invoke it.

### 2. Decision-model client and isolated utility resource

The decision-model client is a provider-agnostic interface `DecisionModelClient`
with typed request and response records. The initial `google` implementation
speaks to the Gemini Decisions API, using `gemini-decision-2` as the primary
model and `gemini-decision-1` only as the quota-exhaustion fallback described in
§ 3. The client interface
and records are separate from chat provider adapters: the decision model is not
a `ProviderAdapter`, is not added to the adapter registry, cannot be selected by
`resolve_target` or `select_model`, never appears in `/v1/models`, and cannot
answer chat completions.

The decision model is registered as an **isolated utility resource** with:

- its own dedicated credential slots and least-recently-used credential
  selection, with per-credential suspension for authentication failures;
- its own quota counters and reservation/reconciliation cycle, enforced per
  **project** (not per credential alias) and tracked per decision model, using a
  reserved internal namespace so it cannot share, consume or be mistaken for
  chat-model quota;
- its own cooldown state and a simple circuit breaker;
- an ordered model chain: primary model first, then the single configured
  fallback model **only** when the primary is quota-exhausted (§ 3). The fallback
  is not a retry and is never used for other failure kinds;
- no automatic per-request retry of a failed decision-model call. An internal
  key failure may suspend that credential so a later request uses another
  configured alias; the current request skips the stage and routes with baseline
  scoring.

A decision-model response supplies, for every configured question, option
probabilities normalized to one or more explicit probability values, a
confidence in `[0, 1]`, and the model version/identifier the provider reports.
Missing, malformed, out-of-range or inconsistent results are an invalid response:
the stage is skipped and the request is routed with baseline scoring. Provider
response bodies and error text are never logged.

### 3. Configuration, credentials and strict $0 enforcement

The `advisory` block is validated with the same strict unknown-key rejection as
other configuration. Presence enables initialization and requires a valid
provider, model, question set, quota dimensions and credentials; invalid or
missing required advisory configuration fails startup closed. If the block is
absent, no advisory credential is required.

The design schema is:

```text
advisory:
  provider: "google"                         # registered decision provider
  model: "gemini-decision-2"                 # primary decision model id
  fallback_model: "gemini-decision-1"        # used only if primary quota is exhausted
  key_aliases: ["primary"]                   # dedicated slots, default ["primary"]
  mode: "shadow"                             # shadow | active, default shadow
  selection_policy: "cheapest_adequate"      # default; quality_first is opt-in
  quota:                                     # required non-empty verified limits
    - resource: "requests"
      limit: <verified free-tier value>
      window_seconds: <verified window>
      reset: "fixed" | "rolling"
      provenance: "published" | "measured"   # placeholder is rejected
    - resource: "tokens"
      limit: <verified free-tier value>
      window_seconds: <verified window>
      reset: "fixed" | "rolling"
      provenance: "published" | "measured"
  fallback_quota:                            # required iff fallback_model is set
    - resource: "requests"
      limit: <verified free-tier value>
      window_seconds: <verified window>
      reset: "fixed" | "rolling"
      provenance: "published" | "measured"
    - resource: "tokens"
      limit: <verified free-tier value>
      window_seconds: <verified window>
      reset: "fixed" | "rolling"
      provenance: "published" | "measured"
  question_set:
    version: "v1"                            # operator-assigned cache/schema version
    questions: [...]                         # versioned definitions, see § 4
  max_input_chars: 2000                      # size cap in characters
  max_system_chars: 400                      # bounded system-prompt excerpt
  cache_ttl_seconds: 300                     # signal cache TTL
  cache_max_entries: 512                     # bounded cache entries
  timeout_seconds: 1.0                       # per-call client timeout
  max_weight_adjustment: 0.2                 # bounded reweighting, 0.0–0.5
  near_tie_margin: 0.02                      # quality_first near-tie band
  disabled_clients: []                       # exact client ids, see § 6
```

Model routing metadata gains a positive `routing.cost` prior (relative free-tier
quota/token consumption per request; lower is cheaper; operator-declared, never a
dollar price) and `routing.weights` gains an optional `cost` weight. The
`cheapest_adequate` policy requires a positive `routing.weights.cost` and a
declared `routing.cost` on every candidate eligible for `model = free`; missing or
invalid cost configuration fails startup validation. The `quality_first` policy
ignores the cost weight and treats it as zero. When the `advisory` block is
absent, disabled, skipped or failed, baseline Milestone 4/5 scoring is unchanged
and no cost component is applied, preserving exact disabled/skipped parity.

`key_aliases` follow the existing alias identifier rules, are unique, and are
subject to the provider's configured compliance key cap (Google permits at most
two). Credential material is environment-only, never in `config.yaml` or logs.
The dedicated environment variable is derived, never configured:
`ROUTER_ADVISORY_<PROVIDER>_KEY_<ALIAS>` (for example
`ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY`). Chat-provider credential variables such as
`GOOGLE_KEY_PRIMARY` are never reused, imported or used as a fallback. Every
declared advisory alias must resolve to a non-empty credential at startup when
the block is present.

Strict $0 is enforced as follows:

- The deployment uses a dedicated Google project with **no billing account
  attached**, and a dedicated advisory API key separate from chat model keys.
  The operator guide records this required project configuration.
- Quota dimensions are required, non-empty and must carry `published` or
  `measured` provenance; `placeholder` dimensions are rejected for the advisory
  resource. The exact free-tier limits and preview API schema are **unverified**
  in the roadmap's background notes (taken from launch coverage and third-party
  guides). Implementation must verify them against Google's own pricing, rate-limit
  and Decisions API documentation before using any numbers, and record the
  verified values and retrieval date in the implementation evidence.
- All decision-model quota accounting is keyed on the utility resource, its
  dedicated project bucket and the requested decision model, not on a credential
  alias. Additional advisory keys in the same project provide credential
  redundancy only and add no capacity. `advisory.quota` governs the primary
  model and `advisory.fallback_quota` (required, non-empty, verified provenance)
  governs the fallback model; setting `fallback_quota` without `fallback_model`
  (or vice versa) fails startup validation. T136 must verify whether the
  provider's limits are per-model or shared per project: if a dimension is
  shared across both models, the resource accounts combined primary+fallback
  consumption against that single shared limit and the fallback creates **no**
  extra capacity for it (it still helps only where capacity is genuinely
  separate, such as a per-model limit the primary has exhausted). If this
  cannot be established from Google documentation, fallback stays disabled and
  the gap is recorded rather than assumed.
- **Quota-exhaustion fallback.** The primary model is tried first. The fallback
  model is attempted at most once for the same request, and only when (a) the
  local quota gate reports the primary model's quota exhausted before the call,
  or (b) the primary call fails with a typed quota/rate-limit error. Timeouts,
  transport/provider errors, invalid responses, authentication failures and
  non-free-tier indications do **not** trigger fallback; they skip to baseline
  exactly as before (a non-free-tier indication also latches the whole stage
  off, including the fallback). If the fallback model is also quota-exhausted,
  the stage skips with `quota_exhausted` and routes with baseline scoring. The
  fallback is an ordered model chain within the same provider/project and the
  same dedicated credentials; it never falls back to a chat key, a chat model or
  a paid tier. The `advisory` record (§ 10) logs `model_used`, whether fallback
  was used (`quota_fallback_used`), and the safe trigger reason; cache keys
  include the ordered model chain and hits report the model that produced the
  cached signals.
- If a provider response/metadata ever indicates a non-free or paid/billing tier,
  or the free-tier state cannot be confirmed as expected once the API contract is
  verified, the stage fails closed: the runtime latches the advisory stage
  disabled in memory, logs a content-free failure reason, makes no further
  decision-model call in that process, and routes with baseline scoring. There
  is no paid fallback. After restart, the dedicated no-billing project remains
  the primary $0 guarantee; the first response is checked again and continues to
  fail closed while the indication persists.
- Quota exhaustion of every model in the chain, active cooldown or an open
  circuit breaker skips the stage before any (further) outbound call. Timeouts,
  provider errors, invalid responses and tier failures never fail the user's
  request.

### 4. Versioned question set and single-call contract

The question set is defined in configuration under `question_set` with:

- `version`: a non-empty version label used in cache keys and decision logs;
- `questions`: a non-empty list of question definitions, each with a unique
  identifier, a prompt string and a non-empty list of unique option labels.
  Identifiers, prompts and options are bounded in length so the request size is
  bounded. Unknown keys or duplicate ids/options are rejected at startup.

Initial version `v1` requires three canonical question identifiers and option
vocabularies so the scoring map is deterministic:

| Question id | Options (canonical labels) | Signal meaning |
| :--- | :--- | :--- |
| `task_type` | `coding`, `agentic_tool_use`, `chat_summarization`, `extraction`, `other` | task category |
| `difficulty` | `"1"`, `"2"`, `"3"`, `"4"`, `"5"` | difficulty on a 1–5 scale |
| `deep_reasoning_needed` | `"no"`, `"yes"` | whether deep reasoning is needed |

Prompts and the version label are configurable; the canonical option labels map
to the defined semantics. Additional questions may be configured and are sent and
logged but have no scoring effect in `v1`. A future question-set version may
change the mapping only with a recorded specification/ADR update.

All questions in the set are sent in **one** decision-model call sharing **one**
input excerpt. The client never issues one call per question.

### 5. Input minimization and caching

Before any call, extract a deterministic minimized excerpt from the normalized
request:

- Use the **most recent user-role message** only. Text content is extracted from
  a string content value or from text parts of a part array; non-text parts
  (images, files, attachments, audio and unknown part types) are ignored.
- Optionally include a bounded excerpt of the system prompt: the concatenated
  text of system-role message(s), taking at most `max_system_chars` from the
  start. The exact excerpt content is never logged or persisted.
- Do **not** extract earlier conversation turns, assistant messages or tool
  calls, `role = "tool"` messages/tool outputs, tool declarations/tool choice
  metadata, `response_format`, or any file/attachment content. This exclusion is
  structural in the extractor's input type: excluded messages/parts are never
  passed to the excerpt builder.
- If no user text exists, skip with a safe reason (`no_user_text`) and make no
  call.
- If the extracted excerpt (user text plus system excerpt) exceeds
  `max_input_chars`, skip with `input_too_large` and make no call. Do not send a
  silently truncated oversized turn.

Signals are cached in memory in a bounded cache with a configurable TTL
(`cache_ttl_seconds`, bounded entry count `cache_max_entries`). The cache key is
a cryptographic hash of the canonicalized excerpt, the question-set version and
question content, and the decision provider/model identifier. The cache stores
only the returned signals/probabilities/confidence, timestamps and metadata; it
never stores the raw excerpt. A cache hit avoids an outbound call and logs
`cache_hit = true`. Expired entries are evicted; the cache is process-local and
not persisted.

Because extraction uses only the latest user turn and system excerpt, an agentic
tool loop that appends assistant/tool messages without a new user turn produces
the same excerpt and reuses the cached classification until the TTL expires or
the user turn changes. This provides once-per-user-turn/session guidance without
requiring conversation state.

### 6. Per-client disable and privacy controls

Because the request plane is a trusted private deployment without client
authentication, per-client control is an explicit policy on an operator-supplied
client identifier, not an authentication or security boundary:

- The router reads the request header `X-Router-Client-Id`. Values are bounded
  identifiers; a valid identifier is matched exactly and case-sensitively
  against `advisory.disabled_clients`. An absent, empty or malformed header is
  classified as `unidentified`, which can also be listed in `disabled_clients`.
- A disabled client is checked before input extraction, cache lookup and any
  decision-model call, in both `shadow` and `active` modes. It skips the stage
  with `client_disabled` and routes baseline. No excerpt leaves the router.
- The identifier is used only for this policy and safe logging. It is not
  persisted, never grants authority, and is documented as spoofable by any caller
  able to set the header; binding it for adversarial use would require client
  authentication, which is outside M8.
- Logs and records include at most the validated client identifier and safe skip
  reason; never the excerpt, credentials or provider error bodies.

Privacy behavior is documented alongside the privacy roadmap: the stage is
off by default; enabling it sends a minimized excerpt to a third party even if
the chat request is later routed to a different provider; free-tier content may
be used by the provider to improve its products; operators control input size,
exclusions, cache TTL, per-client disable and can disable the deployment
completely by removing the `advisory` block. M8 does not implement the optional
exploratory rubric-scoring follow-on; if later added, it remains off by default,
quota-guarded and subject to these same privacy controls.

### 7. Eligible-candidate boundary and bounded influence

Advisory signals enter **after** deterministic filtering and **only** adjust the
configured weights (`quality`, `tool_support`, `latency`, and the relative
quota/token `cost` dimension when the selected policy uses it) used to score the
already-eligible candidates. They never:

- add, remove or re-enable a candidate, or change capability/context/quota/
  cooldown/provider-enabled eligibility;
- modify the existing priors except through the configured bounded adjustments,
  M5 reliability multiplier, observed-latency substitution, score formula or
  deterministic config-order tie-break;
- affect exact-model selection or the excluded list.

The additional `cost` dimension is an operator-declared relative free-tier
quota/token cost prior (`routing.cost > 0`; lower is cheaper; never a dollar
price, preserving strict $0). Its normalized component is:

```text
cost_component = 1 / (1 + routing.cost)        # cheaper prior -> higher component
```

For the initial mapping (`v1`), normalize each question's option probabilities to
sum to one; a missing/invalid question contribution is neutral. Let the returned
confidence be `c_q ∈ [0, 1]`; multiply each question's contribution by its
confidence. Derive:

```text
d = clamp((expected_difficulty - 3) / 2, -1, 1)        # 1..5 -> [-1, 1]
r = clamp(2 * p(yes_deep_reasoning) - 1, -1, 1)
t_tool = p(coding) + p(agentic_tool_use)
t_latency = p(chat_summarization) + p(extraction)

effort_bias   = clamp(d * c_difficulty + 0.5 * r * c_deep, -1, 1)
quality_bias  = effort_bias
cost_bias     = -effort_bias
tool_bias     = clamp(0.5 * t_tool * c_task, -1, 1)
latency_bias  = clamp(-0.5 * d * c_difficulty - 0.25 * r * c_deep
                      + 0.25 * t_latency * c_task, -1, 1)
```

With `max_weight_adjustment` `M` in `[0.0, 0.5]`, the adjusted weights are:

```text
delta_quality   = M * quality_bias
delta_cost      = M * cost_bias
delta_tool      = M * tool_bias
delta_latency   = M * latency_bias
adjusted_weight = base_weight * (1 + delta_dimension)
```

For easy/low-demand requests `quality_bias` is negative and `cost_bias` is
positive, so the quality weight shrinks and the cost weight grows; for demanding
requests the reverse occurs, preferring a more capable model when adequacy
requires it. A base weight of zero stays zero, and all factors are positive so the
existing positive-total weight validation is preserved. Effective adjusted
weights are normalized by their total exactly as M4 does, the existing M5
reliability multiplier is applied to the resulting base score, and the final
score is clamped to `[0, 1]` as before. Every adjustment factor, effective weight,
baseline score, adjusted score and delta is recorded. Setting
`max_weight_adjustment` to `0` yields no score change. The mapping is versioned
with the question set; changing it requires a recorded decision, not merely a
configuration edit of option labels.

### 8. Selection policy

The explicit configuration flag `advisory.selection_policy` chooses between two
policies. It implements the clarified global definition that "best" means the
cheapest model that will adequately complete the request (ROADMAP §3.9;
CONSTITUTION §2.4).

1. **`cheapest_adequate`** (default). Signals may adjust scoring across all
   eligible candidates using the bounded cost-aware weights in § 7. The policy
   prefers the lowest relative quota/token-cost candidate that is expected to
   complete the request adequately: simple requests reduce quality emphasis and
   raise cost emphasis (for example, selecting Muse Ember over Gemini Neon when
   Muse Ember is adequate and cheaper against set token limits), while demanding
   requests raise quality emphasis so a stronger candidate wins when needed. No
   eligible candidate is excluded or added; hard constraints and adequacy of
   declared capability remain deterministic requirements. Every candidate's cost
   prior, adjusted weight, baseline/adjusted score and selection are recorded.
2. **`quality_first`** (explicit opt-in; ignores the cost weight, treating it as
   zero). Preserves the earlier quality-first concentration behavior: advisory
   signals may only reorder candidates that are near-ties in the baseline score.
   Candidates whose baseline score is within `near_tie_margin` of the top
   baseline score form the near-tie band; signals may choose the highest adjusted
   score within that band, but no candidate outside the band can win. Signals are
   always logged; they do not admit ineligible models or override the baseline
   top outside the band. Default `near_tie_margin` is `0.02` on the normalized
   `[0, 1]` score; `0` restricts influence to exact ties. Choosing
   `quality_first` never changes the default silently and requires explicit
   configuration.

In both policies, the winner is chosen deterministically from the effective
scores with configuration-order tie-breaking. No history, adaptive state or
stickiness is added by M8; repeated requests with the same inputs remain
deterministic. When signals are disabled, skipped or invalid, baseline M4/M5
scoring applies unchanged regardless of the configured policy.

### 9. Shadow mode

In `mode: shadow`, the stage performs the same admission checks, minimized
extraction, cache lookup, decision-model call and hypothetical weight/score
calculation as `active`, subject to the same privacy, per-client disable, quota,
cooldown and circuit-breaker controls. It logs returned signals, score
adjustments and the hypothetical selected model (`hypothetical_selected`), but
the actual routing decision uses baseline weights and baseline scores:
`weights`, `selected`, candidates, scoring, excluded list and response are
unchanged from Milestone 4/5 behavior. Shadow mode still consumes dedicated
decision-model quota and sends the minimized excerpt; it is covered by the same
opt-in and privacy rules.

### 10. Explainable decisions

Every `RoutingDecision` for `model = free` carries an optional typed
`advisory` record when the advisory block is configured. Both applied and skipped
decisions record enough to understand the outcome. The record is content-free
and closed-schema (`extra="forbid"`) and includes:

- `mode` (`shadow` or `active`) and `status` (`evaluated`, `shadowed` or
  `skipped`);
- `skip_reason` when the stage did not produce valid signals (for example
  `client_disabled`, `single_candidate`, `no_user_text`, `input_too_large`,
  `quota_exhausted`, `cooldown`, `breaker_open`, `timeout`, `provider_error`,
  `invalid_response`, `non_free_tier`);
- `question_set_version` and the questions asked as a bounded list of
  `{question_id, option_probabilities, confidence}` records;
- `signals_applied` (true only when valid signals actually influenced scoring),
  `weight_adjustments` and `adjusted_weights`, and per-eligible-model
  `score_adjustments` containing declared relative cost prior, baseline score,
  adjusted score and delta;
- `baseline_selected`, `hypothetical_selected` and the actual `selected`;
- `latency_ms`, `cache_hit` and the `selection_policy` in force;
- model-chain outcome: `model_used` (the decision model that produced the
  signals, or the model attempted when skipped for quota), `quota_fallback_used`
  (true only when the fallback model produced the signals after primary quota
  exhaustion), and the safe fallback trigger (`primary_quota_exhausted` local
  gate or primary quota/rate-limit provider error) when applicable.

The routing log includes this record through the explicit logging allowlist. It
never includes the input excerpt, prompts' raw user text, credentials, provider
response bodies/error text, or raw request payloads. When the advisory block is
absent, no `advisory` record or field is emitted and routing logs are exactly the
baseline records.

### 11. Graceful degradation and failure isolation

The advisory stage is best-effort and must never fail a user request. Skip the
stage and route with baseline scoring when:

- the deployment disabled it, the client is disabled, there are fewer than two
  eligible candidates, no user text can be extracted, or input exceeds the cap;
- every model in the configured chain is quota-exhausted (primary exhaustion
  alone first tries the fallback model once, § 3), the resource is cooling down,
  or the circuit breaker is open;
- the decision-model call times out, returns a non-quota error, returns an
  invalid or inconsistent response, or lacks usable credentials (none of these
  trigger the quota fallback);
- a non-free-tier indication trips the fail-closed latch.

The circuit breaker is simple: a configurable or documented consecutive-failure
threshold (default 3) opens the breaker for a documented cooldown (default 30
seconds) so repeated failure bursts stop making outbound calls; after the reset
period a single probe may close it again on success. Cooldown and breaker state
are process-local; dedicated quota counters use the existing persistent quota
mechanism where available so restart does not reset quota consumption. A
decision-model failure never changes chat-model quota, cooldowns, fallback rules
or response status.

### 12. Rollout, shadow evaluation and promotion criteria

The stage starts off by default. After implementation, shadow mode is evaluated
against real workloads including OpenHands/agentic tool use and nontrivial chat,
using the recorded advisory logs and M5 observed outcomes. Promotion to `active`
is an explicit configuration change and happens only if all criteria below are
met and recorded in the milestone report:

1. **Coverage:** at least 100 `free` decisions with more than one eligible
   candidate over at least 7 calendar days, including at least 20
   OpenHands/agentic-tool requests and at least 20 non-tool chat/extraction
   requests.
2. **Operational health and $0:** at least 95% of eligible decision-model calls
   produce valid signals (cache hits count as valid reuse); every skip has a
   safe recorded reason; no user request fails because of the advisory stage;
   every configured decision-model quota dimension stays within its verified
   free-tier limit; and no non-free-tier indication occurs.
3. **Outcome evidence:** at least 20 decisions where the hypothetical advisory
   selection differs from the baseline selection and both candidate models have
   M5 observed estimates meeting their sample floors. On that sample, the
   hypothetical choices must show no regression in observed request success or
   tool-call validity and no increase in retries, and must improve at least one
   primary outcome: observed success rate or tool-call validity by at least 2
   percentage points, mean observed latency by at least 10%, or projected
   relative quota/token consumption reduction of at least 10% versus baseline
   without an outcome regression (the primary outcome for the default
   `cheapest_adequate` policy).
4. **Privacy and documentation review:** logs contain no excerpt, prompt, secret
   or raw provider error text; per-client disable and input minimization behave
   as specified; operator/privacy documentation records the enabled state and
   the evaluation report. If M5 estimates or the minimum sample are not
   available, the report falls back to manual log review, but promotion cannot
   be claimed under this criterion until the sample exists.

If criteria are not met, the stage stays disabled or in shadow; no automatic
promotion is implemented. The shadow-evaluation report records sample sizes,
skip reasons, quota and tier status, metric deltas and the promotion decision.

### 12.1 Weight-magnitude calibration

The magnitude of advisory influence is a deliberate operator calibration, not an
automatic or adaptive process. `max_weight_adjustment` is the primary magnitude
control; `near_tie_margin` (under `quality_first`) and `selection_policy`
determine whether a change in score can affect the winner. Calibration is
performed against recorded shadow evidence before promotion:

1. **Define the objective and guardrails first.** Select the primary outcome from
   the § 12 outcome thresholds before examining candidate values. Guardrails
   require no regression in observed success or tool-call validity, no increase in
   retries, and no unexplained latency or quota regression. Evaluate
   OpenHands/agentic/tool-use requests separately from non-tool chat/extraction
   requests where sample sizes permit.
2. **Replay shadow records offline.** Recompute adjusted weights, scores and
   hypothetical selections from recorded advisory records for a pre-declared grid
   of `max_weight_adjustment` values across `[0, 0.5]`, including at least `0`,
   `0.1`, `0.2`, `0.3`, `0.4` and `0.5`. Under `quality_first`, also evaluate
   candidate `near_tie_margin` values including `0`, the default `0.02`, and at
   least one wider value. Evaluate each selection policy separately, with
   relative quota/token consumption and adequacy/outcome guardrails as the
   primary comparison for `cheapest_adequate`. Calibration makes no
   decision-model call and spends no additional utility quota.
3. **Use a separate validation period or sample** from the one used to choose the
   value where the evidence supports it. Do not claim success using only the same
   records that selected the value; record small-sample and overfitting
   limitations.
4. **Choose the smallest magnitude that meets the objective and all guardrails**
   for the workloads being promoted. A larger value is not preferred merely because
   it changes more selections. If no value meets the criteria, do not promote and
   remain in `shadow`, recording the unmet gap. No value is claimed optimal.
5. **Record the calibration decision.** Record candidate values, sample sizes,
   per-workload results, selected and rejected values, policy and margin,
   rationale, and limitations in the promotion report and operator documentation.
   The selected values are explicit configuration; no runtime auto-tuning, learned
   magnitude or live search is added.

## Behavioral Rules

1. With no `advisory` block, behavior is identical to the existing M4/M5/M6
   baseline; no decision-model call, credential requirement or log field is added.
2. The decision model is never a chat model: it cannot appear in `/v1/models`,
   be selected for chat, or decide eligibility, quota availability, capability
   fit or context fit.
3. Signals are consulted only for `model = free` when more than one candidate
   remains after deterministic eligibility filters.
4. Signals only adjust configured weights among eligible candidates within the
   configured `max_weight_adjustment`; scores are normalized and clamped and the
   existing M5 reliability multiplier, observed latency and config-order
   tie-breaking remain unchanged. Under `cheapest_adequate`, the relative
   quota/token `cost` weight and `routing.cost` priors participate; under
   `quality_first`, the cost weight is treated as zero.
5. The default `selection_policy` is `cheapest_adequate`, implementing the
   clarified global definition that "best" means the cheapest model that will
   adequately complete the request (ROADMAP §3.9; CONSTITUTION §2.4);
   `quality_first` is explicit opt-in and never changes the default silently.
6. Every decision-model call uses only the minimized latest-user/system excerpt
   within the configured cap, excludes tool outputs and file/non-text content by
   default, and sends all questions in one call sharing one input.
7. Signals are cached by input/question-set/provider-model hash with a TTL in a
   bounded cache containing no raw excerpt; agentic tool loops reuse signals for
   an unchanged user turn.
8. A client listed in `disabled_clients` (including `unidentified`) causes no
   extraction, cache use or outbound call in either shadow or active mode.
9. Decision-model credentials are environment-only, dedicated by derived name,
   never in `config.yaml` or logs, never shared with chat providers, and never
   silently fall back to another credential.
10. Decision-model quota, cooldown, key pool and circuit breaker are isolated
    from chat models; quota is accounted per project and per decision model so
    extra aliases add no capacity, and quota tracked by the utility resource is
    keyed separately for the primary and fallback models (combined where the
    provider's limit is shared per project).
11. The stage is strict $0: verified free-tier quota dimensions are required
    for every model in the configured chain, dedicated no-billing project usage
    is documented, a non-free-tier indication latches the stage disabled, and
    there is no paid fallback.
12. Primary quota exhaustion (local gate or typed quota/rate-limit provider
    error) attempts the fallback model at most once for the same request; other
    failures and exhaustion of the whole chain skip the stage and leave the user
    request to be routed with baseline scoring; no decision-model failure fails
    the request.
13. Shadow mode computes and logs hypothetical signals/choices without changing
    actual weights, scores, ranking or selection; active influence only after the
    promotion criteria are recorded as met.
14. Every evaluated or skipped `free` decision under a configured advisory block
    has a content-free `advisory` record in structured logs; no excerpt, secret
    or raw provider error text is logged.
15. No exploratory rubric scoring of responses is implemented in M8.
16. Weight magnitude, selection policy and (under `quality_first`) near-tie
    margin are calibrated offline from recorded shadow evidence before
    promotion; the smallest setting meeting the outcome, adequacy and guardrail
    criteria is chosen, and no automatic tuning or live search is implemented.

## Acceptance Scenarios

1. **Disabled parity.** Without an `advisory` block, no advisory credential is
   required, no outbound decision-model call occurs, and every existing routing
   and explicit-model test behaves exactly as before.
2. **Eligibility boundary.** With advisory active, ineligible candidates
   (capability, context, quota, cooldown or provider-disabled) remain excluded and
   cannot be admitted by any decision-model signal; excluded records are
   unchanged.
3. **Bounded scoring.** Two eligible candidates with different priors are scored
   with signal-adjusted weights; the maximum weight change never exceeds
   `max_weight_adjustment`, scores remain in `[0, 1]`, and M5 reliability and
   latency rules still apply.
4. **Default policy.** With `selection_policy` omitted, `cheapest_adequate`
   applies cost-aware bounded scoring so simple requests prefer the cheapest
   eligible model expected to complete adequately (for example a cheaper
   token-limit candidate over a stronger one), while demanding requests raise
   quality emphasis so a stronger candidate wins when needed; `quality_first`
   must be explicitly set to restrict influence to the near-tie band and ignore
   the cost weight.
5. **Shadow mode.** In `mode: shadow`, a valid signal that would produce a
   different hypothetical winner yields baseline `selected`, weights and
   candidate ordering, while logs contain the signals, adjustments and
   `hypothetical_selected`.
6. **Minimized input.** A request with multiple turns, system prompt, assistant
   tool calls, tool outputs and image/file parts sends only bounded latest user
   text plus bounded system excerpt; tool outputs/file content are absent from the
   decision request.
7. **Size cap and missing text.** A user turn over `max_input_chars` or a
   request with no text user turn skips the stage with the safe reason and makes
   no call.
8. **Cache and tool loop.** Two turns in an agentic tool loop with unchanged
   latest user turn reuse the cached signals within TTL without a second call;
   changing the user turn or TTL expiry causes a new call; the cache never stores
   the excerpt.
9. **Per-client disable.** A request whose `X-Router-Client-Id` is in
   `disabled_clients`, or an unlabeled request when `unidentified` is disabled,
   makes no decision-model call and records `client_disabled` in both modes.
10. **Dedicated credentials and $0.** With the block present but its dedicated
    environment variable missing, startup fails; supplying only a chat Google key
    does not satisfy it; multiple advisory aliases share one project quota bucket
    and add no capacity; a non-free-tier indication disables the stage and skips
    all later calls without failing requests.
11. **Failure isolation and quota fallback.** Timeout, non-quota provider error
    and invalid probabilities each skip the stage without triggering fallback,
    return the normal chat response, and route identically to baseline
    (M4/M5 behavior), with no change to chat quota. Primary quota exhaustion
    (local gate or typed quota/rate-limit error) attempts the fallback model at
    most once and logs `quota_fallback_used` with `model_used`; exhaustion of
    the whole chain, cooldown and open breaker skip the stage the same way.
12. **Single candidate and explicit model.** With only one eligible candidate or
    an explicit model request, the decision-model client is not called even when
    enabled.
13. **Explainable logs.** A configured decision logs questions asked (ids,
    probabilities, confidence), applied flag, weight and score adjustments,
    selected/hypothetical selections, latency, cache hit and skip reason where
    applicable; a sentinel excerpt/secret never appears in logs or errors.
14. **Shadow evaluation and promotion.** The shadow report records coverage,
    health, quota and outcome comparisons against the defined criteria; active
    mode is not enabled in configuration until the report evidences them.
15. **Question-set versioning.** Two configurations with different question-set
    versions/content produce separate cache entries and distinct version labels
    in logs; malformed/duplicate question definitions fail startup validation.
16. **Weight calibration.** Recorded shadow decisions can be replayed offline
    across the pre-declared `max_weight_adjustment` and (under
    `quality_first`) `near_tie_margin` grid without additional provider calls;
    the selected value is the smallest that meets the defined outcome, adequacy
    and guardrails, or the report records that no value qualifies; the chosen
    value, sample, policy and limitations are recorded and no automatic tuning
    occurs.

## Edge Cases

- An empty or whitespace-only user message has no usable text and skips with
  `no_user_text`.
- A system prompt longer than `max_system_chars` contributes only its bounded
  excerpt; a user turn exceeding the total size cap skips rather than truncating.
- A part array containing only non-text/file/image parts yields no user text and
  skips.
- A client header with invalid characters or excessive length is classified as
  `unidentified`; no arbitrary header value reaches logs.
- A decision response missing a question, with probabilities that do not sum to a
  positive finite total, or confidence outside `[0, 1]` is invalid and skipped.
- A response with valid probabilities for only canonical questions while extra
  configured questions are missing is invalid; all configured questions must be
  answered in the single call.
- Cache entries for an old question-set version are not reused after a config
  change; bounded entries evict oldest/expired entries deterministically without
  affecting routing correctness.
- An advisory key authentication failure suspends that alias and skips the
  current stage; it never falls back to a chat-provider Google key.
- Clock adjustments cannot extend TTL indefinitely; expired entries are treated as
  misses, and cache hits never call the client.
- A non-free-tier indication is latched for the process; subsequent requests skip
  even if their inputs are cached or the breaker resets.
- Existing administrative mutations publishing a new runtime snapshot do not
  reset advisory cache/quota/breaker state or alter advisory eligibility rules.
- If a request is streaming, routing (and any advisory decision) occurs before
  stream start once, identically to unary; no per-chunk call is made.

## Error Behavior

Advisory configuration errors are startup `ConfigError`/validation failures when
the `advisory` block is present: unknown keys, invalid provider/model, malformed
or duplicate question definitions/options, missing/placeholder quota dimensions,
invalid ranges, malformed aliases, exceeding the provider key cap, or missing
dedicated credential variables. When the block is absent, no advisory validation
runs.

Runtime decision-model failures are converted to safe skip reasons and never
surface to the client. There is no new HTTP error code or response field for
advisory failures. Decision-model credentials, prompt excerpts, probabilities'
raw provider exception text and tier metadata details are excluded from error
responses, logs and audit records; only typed safe reasons and bounded numeric
metadata are recorded.

## Security / Privacy Considerations

Enabling the advisory stage sends a minimized, potentially sensitive excerpt of
the latest user turn and system prompt to a third party even though the chat
request may later be delivered to a different provider. The stage is therefore
off by default, requires explicit deployment opt-in, excludes tool outputs and
file/non-text content, caps input size and skips oversized inputs, caches only
hash-derived signals without storing the raw excerpt, supports per-client disable
on a trusted request plane, and is documented alongside the privacy roadmap
(including the provider's free-tier data-use terms). No prompt, completion, tool
argument, tool-result body, provider error text, API key or configuration secret
is persisted or logged by M8. The decision-model credential is independent of chat
provider keys and the Admin API/master key ring; $0 is preserved by a dedicated
no-billing project, required verified free-tier quota dimensions and fail-closed
behavior with no paid fallback.

## Clarifications Recorded

- **Shadow mode vs ADR-0013.** ADR-0013 rejected live shadow chat-policy
  experiments for M5 because they spend shared chat quota and expose the operator
  to selections not requested. M8's roadmap explicitly requires shadow mode for
  the advisory stage. M8 shadow mode is limited to the opt-in advisory utility
  resource, consumes only its dedicated free-tier quota, sends only the minimized
  excerpt already authorized by enabling the block, never creates shadow chat
  traffic, and changes no chat routing. It does not overturn ADR-0013's rejection
  of shadow chat-policy experiments.
- **Per-client disable without client authentication.** The request plane has no
  client authentication in M8. `X-Router-Client-Id` is explicitly a trusted-plane
  policy signal, not an authority; absent/malformed values map to `unidentified`,
  which can be disabled. This is sufficient for the single-user private
  deployment and is not claimed as adversarial multi-tenant isolation.
- **Cheapest-adequate default.** On 2026-12-30 the operator amended ROADMAP
  §3.9 and CONSTITUTION §2.4 so "best" means the cheapest model that will
  adequately complete the request. `cheapest_adequate` is therefore the default
  `selection_policy`; `quality_first` preserves the earlier near-tie behavior as
  an explicit opt-in. Relative quota/token cost is modelled as an
  operator-declared `routing.cost` prior (lower is cheaper), not a dollar price,
  preserving strict $0; adequacy is enforced through deterministic capability/
  context eligibility plus the bounded signal-driven quality/cost weight
  adjustment.
- **Promotion criteria.** Criteria in § 12 are defined before implementation and
  combine coverage, operational/$0 health and outcome non-regression/improvement
  with a minimum disagreement sample; promotion is explicit, never automatic.
- **Decision model chain.** The primary is Gemini Decision 2
  (`gemini-decision-2`); Gemini Decision 1 (`gemini-decision-1`) is attempted only
  when the primary model's quota is exhausted (§ 3). Fallback never triggers on
  timeouts, non-quota provider errors, invalid responses, auth failures or
  non-free-tier indications, and never becomes a paid/chat fallback.
- **Unverified provider facts.** The Gemini Decision 2 and Decision 1 latency,
  pricing, rate-limit and API-schema facts in the roadmap background are
  unverified, including whether free-tier limits are per-model or shared per
  project. Implementation task T136 must verify them against Google's own
  documentation before code relies on them; no unverified figure is a requirement
  of this spec, and an unverifiable shared-quota scope disables the fallback
  rather than assuming extra capacity.
- **Optional rubric scoring.** Not implemented in M8; remains an off-by-default,
  quota-guarded, privacy-reviewed follow-up.

## Explicit Non-Goals

- The decision model determining eligibility, quota availability, capability fit
  or context fit.
- Using the decision model to answer chat requests or adding it to `/v1/models`,
  the chat adapter registry or `model = free` selection candidates.
- Paid usage, paid fallback, billing APIs or automatic account upgrades.
- Dependence on a single decision provider: the client interface is
  provider-agnostic and the router works normally without the stage or provider.
- Replacing rules-based requirement extraction, hard constraints or the M4/M5
  scoring formula.
- Admin API endpoints, Web UI controls, client authentication, RBAC or a new
  persistence schema for advisory configuration/state in M8.
- Exploratory rubric-style response scoring in M8.
- Logging or persisting prompt/completion content beyond the transient minimized
  excerpt sent to the decision client.
