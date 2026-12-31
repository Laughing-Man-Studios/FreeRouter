# ADR-0016: Decision-Model Signals Adjust Only Bounded Weights Among Eligible Candidates

**Date:** 2026-12-20
**Amended:** 2026-12-30 — the operator redefined "best" as the cheapest model
that will adequately complete the request and amended CONSTITUTION §2.4 and
ROADMAP §3.9. The default selection policy is now `cheapest_adequate` with a
relative quota/token cost prior; the earlier near-tie quality-first behavior is
retained as explicit opt-in `quality_first`.
**Status:** Accepted
**Driver:** Robert Gibb (Wan Toc)
**Constrained by:** CONSTITUTION §2.4 (cheapest adequate over distribution,
amended 2026-12-30), §2.5 (adequacy and cost over latency), §3.9 (cheapest
adequate concentration, amended 2026-12-30), §9 (privacy and explainability);
ADR-0010 (static priors and deterministic concentration); ADR-0012 (observed
telemetry and reliability multiplier); ADR-0013 (offline replay over live shadow
chat-policy experiments)
**Related:** `specs/008-decision-model-advisory-routing/spec.md` §§ 1, 7–12;
`specs/008-decision-model-advisory-routing/plan.md` §§ 4–5; ADR-0017 (isolated
decision-model utility resource, privacy and $0 controls)

## 1. Context

ROADMAP Milestone 8 asks for an advisory decision-model stage that classifies an
incoming request (for example task type, difficulty and need for deep reasoning)
so that a `free` request can be scored with knowledge the static priors and M5
outcome telemetry do not contain. The same roadmap asks for strict $0 operation,
privacy controls, graceful degradation, an explanation for every decision, shadow
evaluation and explicit promotion criteria.

Four existing contracts bound what the stage may do:

- **Eligibility is deterministic.** Capability fit, context fit, provider
  availability, quota/cooldown capacity and priors decide which models may serve a
  request (M3/M4). A classifier is not an authority on hard constraints.
- **M4 scoring is static weights.** `quality`, `tool_support` and `latency` are
  normalized configured weights; ties break by configuration order. M5 adds only a
  bounded reliability multiplier and observed-latency substitution after that base
  score (ADR-0012).
- **§3.9 now defines "best" as cheapest adequate.** On 2026-12-30 the operator
  amended CONSTITUTION §2.4 and ROADMAP §3.9: "best" means the cheapest model that
  will adequately complete the request, not the highest-quality model available. A
  simple request should use a cheaper adequate model (for example Muse Ember over
  Gemini Neon) to conserve token/quota limits. The earlier quality-first
  concentration remains available as explicit opt-in `quality_first`, but the
  default policy must implement the amended definition.
- **ADR-0013 rejected live shadow chat-policy experiments.** Running a candidate
  chat policy on real traffic spends shared chat quota and returns selections the
  operator did not request.

The open design questions were therefore how advisory signals enter scoring,
how the default `cheapest_adequate` policy selects the cheapest adequate model
while conserving quota, how shadow mode relates to ADR-0013, what is logged, and
when the stage may influence live routing.

## 2. Decision

**Decision-model output is an advisory signal applied only after deterministic
filtering, only to the bounded metric weights of the already-eligible candidates,
and only under an explicit selection policy. It never determines eligibility and
never changes the M4/M5 scoring formula, though under the default
`cheapest_adequate` policy the configured weights include a relative quota/token
`cost` dimension. Active influence begins only after recorded promotion
evidence.**

1. **Eligibility boundary.** The advisory stage runs for router-controlled
   `model = free` requests only, after capability, context, provider, quota,
   cooldown and priors filtering has produced the eligible candidates. It is
   invoked only when more than one eligible candidate remains. Its output cannot
   add, remove, re-enable or reorder the excluded list, affect explicit-model
   requests, or alter any exclusion reason or detail.
2. **Bounded weight adjustment.** For question-set `v1`, task-type, difficulty and
   deep-reasoning signals derive finite confidence-weighted biases for the
   configured dimensions (`quality`, `tool_support`, `latency`, and under
   `cheapest_adequate` relative quota/token `cost`) exactly as defined in spec
   § 7. Difficulty/deep-reasoning effort raises `quality` and lowers `cost`
   emphasis for demanding requests, and lowers `quality` while raising `cost`
   emphasis for simple requests. Relative cost is an operator-declared positive
   `routing.cost` prior for free-tier quota/token consumption (lower is cheaper;
   never a dollar price), normalized to `cost_component = 1 / (1 + routing.cost)`.
   `max_weight_adjustment` is bounded to `[0, 0.5]`; each factor is applied as
   `adjusted_weight = base_weight * (1 + delta)`, so a zero base weight stays
   zero. Effective weights are renormalized by their total and the existing M4
   base score, M5 reliability multiplier, observed-latency substitution, clamp to
   `[0, 1]` and configuration-order tie-break are preserved. A zero adjustment
   reproduces baseline scores exactly.
3. **Versioned mapping.** The signal-to-weight map is tied to the configured
   question-set version. Extra questions may be configured and logged but have no
   scoring effect in `v1`. Changing the mapping requires a recorded
   specification/ADR update, not only a configuration edit.
4. **Selection policy is explicit, with `cheapest_adequate` as the default.**
   `advisory.selection_policy` selects between:
   - `cheapest_adequate` (default): implements the amended §3.9/CONSTITUTION
     §2.4 definition. Signals adjust the cost-aware weights across all eligible
     candidates with the same bounded adjustment, allowing simple requests to
     select the cheapest model expected to complete adequately (for example a
     cheaper token-limit candidate over a stronger one) while demanding requests
     restore quality emphasis. Hard capability/context/quota constraints stay
     deterministic. No eligible candidate is removed or added. Cost metadata
     (`weights.cost > 0` and `routing.cost > 0` on every candidate eligible for
     `model = free`) is required and validated at startup when this policy is
     configured.
   - `quality_first` (explicit opt-in): preserves the earlier near-tie behavior
     and ignores the cost weight (treats it as zero). Candidates whose baseline
     score is within `near_tie_margin` (default `0.02`, `0` means exact ties) of
     the top baseline score form a near-tie band; signals may select the highest
     adjusted score within that band, and a candidate outside the band cannot
     win. Signals still inform logs. Choosing it is an operator policy decision
     and never becomes a default silently.
5. **Determinism.** No history, adaptive state, stickiness or learned mapping is
   added. Repeated requests with the same inputs, snapshot and signals produce the
   same ranking.
6. **Shadow mode is limited to the advisory utility resource, preserving
   ADR-0013.** In `mode: shadow`, the full admission, extraction, cache, utility
   resource and decision-model call runs subject to the same quotas and privacy
   controls, and hypothetical adjusted weights, scores and winner are logged. The
   actual weights, scores, candidate ordering, selected model, response and chat
   quota are baseline. Shadow sends no chat traffic and makes no shadow chat-model
   call; it spends only dedicated advisory free-tier quota. This does not reopen
   ADR-0013's rejection of live shadow chat-policy experiments.
7. **Active mode is a promotion, not a default.** A configured block starts in
   `shadow`. `active` is an explicit operator configuration change only after the
   spec § 12 criteria are met and recorded: coverage (at least 100 multi-candidate
   `free` decisions over at least 7 calendar days, including at least 20 agentic
   tool-use and 20 non-tool chat/extraction requests), operational health and $0
   (at least 95% valid signals, safe reasons for every skip, no request failures
   from the stage, no quota-dimension breach, no non-free-tier indication),
   outcome evidence (at least 20 disagreements where both candidates meet M5
   sample floors, no regression and at least one improvement threshold), and
   privacy/documentation review. No automatic promotion exists. If evidence is
   missing, the stage stays shadow/disabled and the gap is recorded.
8. **Every configured `free` decision is explainable and content-free.** A typed,
   frozen, `extra="forbid"` optional `advisory` record on `RoutingDecision` and in
   the `routing_decision` log carries mode, status/safe skip reason, question-set
   version, per-question option probabilities and confidence, `signals_applied`,
   weight adjustments and adjusted weights, per-candidate cost prior,
   baseline/adjusted scores and deltas, baseline/hypothetical/actual selections,
   latency, cache-hit flag and `selection_policy`. It contains no excerpt, prompt,
   raw provider text, error body or credential. When the block is absent no record
   or log field is emitted.
9. **Failure is isolation.** Every decision-model failure (config-independent
   runtime failure, timeout, provider/transport error, invalid response, quota
   exhaustion, cooldown, open breaker, non-free-tier latch, disabled client,
   missing/oversized input, single candidate) maps to a safe skip reason and
   baseline M4/M5 routing. No new HTTP error or response field is introduced, and
   a failure never changes chat quota, cooldown, fallback rules or provider state.
10. **Magnitude is calibrated from shadow evidence, not guessed or auto-tuned.**
    `max_weight_adjustment` is the primary magnitude control, with
    `selection_policy` and (under `quality_first`) `near_tie_margin` determining
    whether a score change can affect the winner. Before promotion, recorded
    shadow decisions are replayed offline over a pre-declared grid:
    `max_weight_adjustment` across `[0, 0.5]` including `0`, `0.1`, `0.2`, `0.3`,
    `0.4` and `0.5`, and, under `quality_first`, candidate `near_tie_margin`
    values including `0`, the default `0.02` and a wider value. Each selection
    policy and workload class is evaluated separately against relative
    quota/token consumption and adequacy/outcome guardrails, with a separate
    validation period or sample where available. The operator selects the
    smallest magnitude that meets the pre-declared objective and guardrails, or
    records that no value qualifies and remains in `shadow`. The procedure is
    specified in spec § 12.1. Calibration makes no extra decision-model call, and
    no runtime auto-tuning, learned magnitude or live search is added.

## 3. Reasoning

**Eligibility is a safety and correctness boundary, not a preference.** A
classifier cannot verify that a model supports tools, fits the context window or
has quota. Letting it add or remove candidates would put an advisory model in the
position of overriding hard constraints and the deterministic excluded list that
operators and tests depend on. Applying signals after filtering is the only
boundary that keeps M3/M4 guarantees intact.

**Adjusting weights preserves every scoring invariant the project has tested.**
Renormalizing adjusted weights uses the same formula M4 already validates. To
avoid silently renormalizing the established M4 dimensions when the stage is
absent or skipped, a cost weight only participates when an advisory block is
configured and valid signals run under `cheapest_adequate`; absent, disabled,
skipped or failed paths keep exact M4/M5 baseline scores. A bounded multiplicative
factor keeps bias proportional to the operator's configured weights, leaves zero
weights zero, and allows the M5 multiplier to compose unchanged after the base
score.

**The default must implement the amended §3.9 definition of "best".** The
operator amended CONSTITUTION §2.4 and ROADMAP §3.9 so "best" means the cheapest
model that will adequately complete the request, not the highest-quality model
available. A simple task should select Muse Ember over Gemini Neon when Muse
Ember is adequate and significantly cheaper against configured token limits.
`cheapest_adequate` therefore adjusts `quality` and `cost` weights in opposite
directions with predicted demand: cheap-adequate candidates win simple requests,
while demanding requests raise quality emphasis so a stronger candidate wins when
needed. Adequacy remains anchored by deterministic eligibility and declared
capability; the classifier only adjusts bounded weights, never hard constraints.

**Cost must be relative quota/token consumption, not a dollar price.** The
project is strictly $0 with no billing integration. Operators declare a positive
`routing.cost` prior per model representing relative free-tier quota/token
consumption, normalized to `1 / (1 + cost)`; lower prior means cheaper. Static
priors keep selection deterministic, explainable and credential-free, while
shadow evaluation and calibration compare actual observed consumption before
active promotion.

**Near-ties remain the conservative opt-in behavior.** `quality_first` retains
the earlier near-tie band: outside a small band the baseline score already
expresses the operator's preference with enough margin that a classifier
disagreement is more likely noise than signal. The default records full
hypothetical adjustments so the operator can measure the `cheapest_adequate`
benefit before promotion, and `quality_first` remains available when an operator
explicitly wants quality-first concentration.

**Confidence weighting and bounding are the defence against confident mistakes.**
A decision model's probabilities are not ground truth. Multiplying each
question's contribution by its reported confidence lets an uncertain response
collapse toward neutral, and `max_weight_adjustment` caps the total influence even
for a confident wrong answer. No signal can force an ineligible or zero-weight
route.

**A bound is necessary but the bound's value is an empirical policy choice.**
Choosing one magnitude by intuition either leaves the stage ineffective or lets
classifier noise dominate. Selecting the largest value that changes the most
winners is not a quality argument, and tuning against the classifier's own labels
mistakes agreement for correctness. Offline replay of recorded shadow decisions
makes calibration cheap, reproducible and quota-free; comparing against observed
outcomes and M5 estimates grounds it in the deployment's actual behaviour, and a
separate validation window exposes overfitting. Preferring the smallest qualifying
magnitude keeps routing as close to the established M4/M5 policy as the evidence
allows and avoids claiming an optimum the data cannot establish.

**Shadow mode is a different experiment from the one ADR-0013 rejected.** ADR-0013
objected to running an alternative *chat* policy on shared chat quota and
returning unrequested selections. M8's shadow mode spends only a dedicated
opt-in utility allowance, sends only the minimized excerpt the operator opted into
and changes no chat routing or response. Keeping shadow restricted to the
advisory resource honours ADR-0013's reasoning rather than overriding it.

**Promotion needs pre-declared evidence.** Defining coverage, health/$0, outcome
and privacy thresholds before implementation stops active mode from being enabled
because a few examples looked good. Requiring a minimum disagreement sample and
M5 sample floors makes the outcome comparison meaningful; recording unmet gaps is
an acceptable outcome, and automatic promotion is never implemented.

**Explainability is part of the privacy boundary.** A decision the operator
cannot reconstruct is not reviewable, and an explanation that includes the prompt
leaks what the privacy controls protect. The closed typed record gives the
operator the numeric explanation and safe reasons while the existing logging
allowlist guarantees no content can enter the log.

## 4. Alternatives Considered

**Let the decision model choose the model or filter candidates.** Rejected: it
would override deterministic capability, context and quota eligibility and let an
unverified classifier cause request failures or quota errors.

**Add task-type/difficulty as a fourth or replacement weight.** Rejected:
renormalizes M4 scores even when no signal is available and breaks historical
comparability. Relative cost is an explicit configured dimension required by the
amended objective and participates only under configured active
`cheapest_adequate`; task/difficulty signals remain biases on existing configured
weights.

**Use the decision model as an eligibility feature (for example tool-capable
classification instead of declared capabilities).** Rejected: declared
capabilities with provenance are deterministic and testable; a classifier cannot
be authoritative for capability fit.

**Keep quality-first near-tie behavior as the default after the 2026-12-30
amendment.** Rejected: it treats highest quality as "best", contradicting
amended §3.9 and CONSTITUTION §2.4 and failing to conserve scarce token/quota
capacity for simple requests. Retained as explicit opt-in `quality_first`.

**Sort strictly by lowest cost and ignore quality/adequacy.** Rejected: the
definition is cheapest *adequate*, not cheapest. A static cheap sort could send
demanding requests to models that cannot complete them adequately; deterministic
eligibility plus demand-scaled quality/cost weight adjustment keeps adequacy in
the decision.

**Derive cost from live provider pricing/billing APIs.** Rejected: the project is
strictly $0 with no billing integration, live pricing adds external state and
nondeterminism, and free-tier token/quota limits are the relevant budget.
Operator-declared relative priors plus observed shadow consumption are sufficient
and explainable.

**Unbounded or confidence-ignoring reweighting.** Rejected: a confident error
could dominate the base score, and the operator could not bound the classifier's
influence.

**Adaptive or sticky state learned from advisory outcomes.** Rejected for M8:
creates feedback loops, breaks determinism, needs its own evaluation and
persistence, and is outside the milestone.

**Live shadow chat traffic or a second chat candidate ranking.** Rejected:
conflicts with ADR-0013, spends shared chat quota and would run selections the
operator did not request.

**Automatic promotion when metrics look good.** Rejected: no operator control, no
review of the full criteria, and risk of enabling influence on a partial sample.

**Runtime auto-tuning or a live search for the best magnitude.** Rejected: it
changes routing policy without review, spends utility quota, is difficult to
explain or reproduce, and can chase noise. Calibration is an explicit offline
replay of recorded decisions with a recorded operator choice; no learned
magnitude or feedback loop is added.

**Choosing the largest adjustment that changes the most winners.** Rejected:
change volume is not evidence of improvement, and a larger magnitude amplifies
both useful signal and confident mistakes. The procedure selects the smallest
magnitude that meets the declared outcome and guardrails.

**Calibrating against the decision model's own predicted labels.** Rejected: the
probabilities are not ground truth. Calibration uses observed outcomes and M5
estimates, with classifier labels only as the treatment being evaluated.

**Logging raw prompts or provider responses to explain decisions.** Rejected by
CONSTITUTION §9 and §9.1; the closed numeric record and safe reasons are
sufficient.

**Per-question calls or a second scoring pass for shadow.** Rejected: spends
multiple utility requests per decision and risks inconsistent inputs; one call
gives all questions and shadow is computed from the same validated response.

## 5. Consequences

### Positive

- **Deterministic eligibility and exclusion contracts remain unchanged** and can
  be asserted with advisory active.
- **Signals are bounded, explainable and versioned**, and cannot silently rewrite
  the operator's weights, M5 telemetry or tie-breaking.
- **The default implements the amended §3.9/CONSTITUTION §2.4** cheapest-adequate
  definition, with the earlier quality-first near-tie behavior available as an
  explicit opt-in.
- **Shadow experiments are isolated from chat quota and traffic**, consistent with
  ADR-0013, and produce the evidence needed for promotion.
- **Promotion is an operator decision backed by pre-declared metrics**, and
  failure paths leave the user request unaffected.
- **Magnitude is calibrated against recorded shadow evidence rather than guessed
  or tuned live**, using observed outcomes and a validation split where available.
- **Logs explain both applied and skipped decisions without content leakage.**

### Negative / Trade-offs

- **The default policy depends on operator-declared cost priors.** Relative
  `routing.cost` values are static metadata, not measured prices; inaccurate
  priors can select a candidate that consumes more free-tier capacity than
  intended. Shadow evidence and calibration compare observed consumption before
  active promotion, but the prior still requires maintenance.
- **Classifier errors can harm adequacy or savings.** Probability signals are not
  truth; a misclassified simple request could pick a cheaper model that fails to
  complete adequately, and a misclassified hard request could spend more quota
  than needed. Bounded influence, deterministic capability eligibility,
  adequacy/outcome guardrails, config-order ties and shadow calibration reduce
  but do not eliminate this risk.
- **Scoring now has an async boundary.** The route must capture eligible
  candidates and telemetry estimates before awaiting the advisory runtime and
  finalize from that captured state to avoid drift; baseline sync APIs must be
  preserved.
- **Promotion is demanding.** Minimum sample sizes, duration and M5 floors may
  leave the stage in shadow for a long period on low-volume deployments; that is
  the intended safety trade.
- **Every decision has a richer log record.** Records grow when the stage is
  configured (per-candidate baseline/adjusted scores and per-question signals), so
  retention and log volume increase; logs remain bounded and closed-schema.
- **Question-set and mapping versions must be managed.** Changing questions or
  labels requires version/cache consideration and a recorded decision for mapping
  changes, adding operational discipline.
- **`quality_first` needs its own evidence.** If an operator opts into
  `quality_first`, the outcome comparison must be interpreted with the policy in
  force; the default `cheapest_adequate` report does not automatically validate
  near-tie-only behavior.
- **Calibration can overfit small samples or reward change volume.** The procedure
  mitigates this by declaring the objective and guardrails first, evaluating
  workload classes separately, using a validation period/sample where available,
  and selecting the smallest qualifying magnitude, but a small or unrepresentative
  shadow sample can still produce a poorly calibrated value. The report records that
  limitation rather than claiming optimality.

## 6. Verification

Discharged when:

1. With the advisory block absent, or the stage skipped/failed, `Target`,
   `RoutingDecision` and logs are identical to M4/M5 baseline, and explicit-model
   or single-candidate requests make no decision-model call.
2. Capability, context, provider, quota and cooldown exclusions and the excluded
   list are unchanged with advisory active; no signal admits or removes a model.
3. Spec § 7 mapping tests verify confidence weighting, opposite quality/cost
   bias, relative cost component ordering (`1 / (1 + routing.cost)`), clamping,
   `[0, 0.5]` adjustment bound, zero-weight preservation, normalization, score
   clamp, preservation of M5 reliability/observed latency, config-order tie-break
   and exact parity at `max_weight_adjustment = 0`.
4. Default `cheapest_adequate` selects the cheaper adequate eligible candidate
   across difficulty levels while restoring quality emphasis for demanding
   requests; opt-in `quality_first` ignores the cost weight and reorders only
   within `near_tie_margin` (including `0` = exact ties); neither adds or removes
   a candidate and cost metadata validation fails closed when missing/invalid.
5. Shadow mode with a winner-changing signal produces baseline weights, scores,
   ordering and selected model while logging hypothetical scores and
   `hypothetical_selected`; no chat quota or routing state changes.
6. Applied and skipped decisions emit closed-schema content-free `advisory`
   records/log fields covering spec Scenarios 13 and error paths, and sentinel
   excerpt/secret/provider-error text never appears.
7. Batch 4 records shadow evaluation against every spec § 12 criterion (or the
   unmet gap); active mode is absent from default configuration and enabled only
   after recorded criteria are met.
8. Batch 4 records the spec § 12.1 calibration replay over the pre-declared
   magnitude grid (and `near_tie_margin` under `quality_first`) with selection
   policy/workload segmentation, relative quota/token consumption and
   adequacy/outcome guardrails, a separate validation sample where available,
   explicit selected/rejected values and limitations. Calibration makes no extra
   decision-model call, selects the smallest qualifying value or records that
   none qualifies, and no automatic tuning exists.
9. `make check` and `make test-hermetic` are green without provider credentials.
