# ADR-0017: The Decision Model Is an Isolated, Fail-Closed Utility Resource with Minimized Input

**Date:** 2026-12-20
**Amended:** 2026-12-30 — the Google example chain is now Gemini Decision 2
(`gemini-decision-2`) primary with Gemini Decision 1 (`gemini-decision-1`) as a
quota-exhaustion-only fallback (one attempt, same dedicated credentials/project;
combined accounting where T136 verifies limits are shared per project).
**Status:** Accepted
**Driver:** Robert Gibb (Wan Toc)
**Constrained by:** CONSTITUTION §2.1 (hard $0, no paid fallback), §8.2–§8.3
(quota accounting and persistence boundary), §9 (privacy, no prompt/completion
persistence or logging, explainability); ADR-0002 (environment secrets);
ADR-0003 (key pool, shared project quota); ADR-0005 (asymmetric quota
durability); ADR-0014 (storage boundary, no unnecessary schema)
**Related:** `specs/008-decision-model-advisory-routing/spec.md` §§ 2–6, 11;
`specs/008-decision-model-advisory-routing/plan.md` §§ 1–3, 6;
ADR-0016 (advisory signals and bounded scoring)

## 1. Context

M8 introduces the first outbound call whose result is not a chat completion. It
sends the operator's request text to a third-party decision model, needs its own
credential, consumes provider quota and may fail, time out or be throttled. Three
project commitments make this different from adding another chat provider:

- **Strict $0 with no paid fallback.** The project runs on free tiers. A
  misconfigured key, shared chat credential or non-free-tier account could incur
  charges or exhaust chat capacity.
- **Privacy is structural.** CONSTITUTION §9.1 forbids storing or logging prompt
  and completion content. Routing already handles normalized requests; a
  classifier call must not become a new leak path for earlier turns, tool output,
  files or secrets.
- **No unnecessary schema or coupling.** M6 established managed configuration,
  secrets and SQLite boundaries (ADR-0014/0015), and the quota system already
  persists per-capacity counters. The decision model should reuse infrastructure
  without appearing as a chat model.

The roadmap also carries preview API figures (endpoint shape, latency, rate
limits, free-tier data-use terms) taken from launch coverage rather than primary
documentation. Relying on those figures before verification risks wrong request
code and invalid quota limits.

## 2. Decision

**The decision model is a provider-agnostic, opt-in utility resource completely
separate from chat providers, with dedicated environment-only credentials,
verified project-scoped free-tier accounting, a fail-closed non-free-tier latch,
structurally minimized input and content-free observability. No unverified
provider fact becomes a code default.**

1. **Provider-agnostic client, never a chat adapter.** A new `advisory` package
   defines a `DecisionModelClient` protocol over typed request/response records
   and typed safe failures. The initial `google` implementation calls the Gemini
   Decisions API for `gemini-decision-2` (primary) and, only on primary quota
   exhaustion, `gemini-decision-1` (fallback, one attempt). It is not a
   `ProviderAdapter`, is not registered in the adapter registry, cannot be
   selected by `resolve_target` or `select_model`, never appears in `/v1/models`
   and cannot answer chat completions. All configured questions are sent in one
   call sharing one input excerpt per model attempt; there is no per-question
   call and no automatic retry. The fallback is not a retry: it triggers only on
   the local primary-quota gate or a typed primary quota/rate-limit error.
2. **Verified provider contract gate before provider code.** Implementation task
   T136 retrieves Google's own Decisions API and pricing/rate-limit documentation
   for both `gemini-decision-2` and `gemini-decision-1` and records endpoint/auth,
   request and response schema, model ids, timeout/error behavior (including the
   typed quota error that triggers fallback), per-model vs shared per-project
   free-tier limits/windows, preview availability notes and data-use terms with
   source URLs and retrieval date.
   Roadmap background figures are not defaults. If a required fact cannot be
   verified from documentation, the gap is recorded and the stage fails closed
   rather than guessing.
3. **Dedicated, derived, non-falling-back credentials.** Credentials are
   environment-only and addressed by the derived name
   `ROUTER_ADVISORY_<PROVIDER>_KEY_<ALIAS>` (for example
   `ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY`). The name is never configured in
   `config.yaml`. The resolver never consults chat key variables, `KeyManager` or
   the managed secret store, and never falls back between aliases. Every declared
   alias must resolve at startup when the block is present; errors name only the
   alias and derived variable. Aliases follow existing identifier rules and the
   provider key cap. Key material is `SecretStr` and never enters model dumps,
   logs, errors or records.
4. **Isolated utility resource with project-scoped accounting and a quota-only
   model chain.** `AdvisoryUtilityResource` owns its own key pool (LRU selection,
   per-credential suspension), quota tracker, cooldown, circuit breaker and tier
   latch. Quota is keyed to the dedicated project/model bucket, not alias, so
   multiple aliases in one project share one bucket per model and add no
   capacity. `advisory.quota` governs the primary model and
   `advisory.fallback_quota` (required iff `fallback_model` is set) governs the
   fallback; dimensions are required, non-empty and must have `published` or
   `measured` provenance; `placeholder` is rejected. Where T136 verifies a limit
   is shared per project across both models, consumption is enforced on the
   combined total so fallback creates no phantom capacity; unverifiable scope
   disables fallback. Advisory usage persists through the existing generic
   quota-window mechanism under the reserved namespace
   `("advisory", "<provider>:<model>")` (one bucket per decision model), filtered
   out of chat quota restore and statistics, so restarts retain consumption
   without a new table or migration. Cooldown, breaker and latch are
   process-local.
5. **Strict $0 and fail-closed tier handling.** The required deployment is a
   dedicated Google project with no billing account attached and a dedicated
   advisory API key. If a response or metadata indicates a non-free/paid tier or
   the expected free-tier state cannot be confirmed, the runtime latches the
   advisory stage disabled in memory for the process, logs a safe reason, makes no
   further decision-model call, and routes baseline. There is no paid fallback or
   automatic upgrade. After restart the no-billing project remains the primary
   guarantee and the first response is checked again.
6. **Structural input minimization and capped skipping.** The extractor receives
   only the normalized request and configured limits. It extracts text from the
   most recent user-role message (string or text parts) plus at most
   `max_system_chars` from the start of concatenated system-role text. Earlier
   turns, assistant messages/tool calls, `role = "tool"`/tool outputs, tool
   declarations, `tool_choice`, `response_format`, file/attachment content and
   non-text/unknown parts are excluded by the extractor's input shape and test
   sentinels. No user text skips with `no_user_text`; an excerpt over
   `max_input_chars` skips with `input_too_large` rather than silent truncation.
7. **Hash-only bounded TTL cache.** Signals are cached process-locally in a bounded
   store keyed by a cryptographic hash of the canonicalized excerpt,
   question-set version and content, and provider/model. Values contain only
   validated numeric signals, metadata and timestamps; the raw excerpt is never
   stored. TTL expiry cannot be extended by wall-clock movement; expired entries
   are evicted before oldest entries. Cache hits avoid a call and log
   `cache_hit = true`. An agentic tool loop with an unchanged latest user turn
   reuses the entry until TTL/config changes. Admin snapshot publication does not
   reset cache, quota, cooldown, breaker or latch.
8. **Per-client disable is a trusted-plane policy label.** The router reads a
   bounded `X-Router-Client-Id` header and matches it exactly and case-sensitively
   against `advisory.disabled_clients`; absent, empty or malformed values map to
   `unidentified`, which can also be disabled. The check runs before extraction,
   cache lookup, quota/circuit interaction or any call in both modes and skips
   with `client_disabled`. The identifier is not authentication, is neither
   persisted nor authoritative, and is documented as spoofable by any caller able
   to set the header; client authentication is outside M8.
9. **Content-free observability and fail-open to chat routing.** Logs and
   `advisory` records contain only closed-schema safe reasons, bounded ids and
   numeric signals/adjustments; provider response bodies/error text, excerpts,
   secrets and raw payloads never appear; records also carry `model_used` and
   `quota_fallback_used`. Timeout, non-quota provider/transport error,
   invalid/incomplete response, cooldown, open breaker, non-free-tier latch,
   missing credential at runtime or missing/oversized input skip the stage with
   no fallback attempt; primary quota exhaustion makes exactly one fallback
   attempt, and whole-chain exhaustion then skips. All skip paths leave chat
   routing, quota, cooldown, fallback, response and status to baseline M4/M5
   behavior. No request fails because the advisory stage failed, and no new HTTP
   error or response field exists.
10. **No new dependencies, schema, Admin API or Web UI.** The stage uses existing
    HTTP, Pydantic and quota infrastructure, adds no table/migration, is not
    exposed in the Admin API, Web UI or managed configuration snapshots, and is
    configured only at startup via `config.yaml`/environment. The shipped
    `config.yaml` contains no `advisory` block.

## 3. Reasoning

**Sharing chat credentials would blur billing and capacity.** A chat key belongs
to the chat project bucket; using it for advisory calls would consume chat quota
and make a non-free chat key silently authorize third-party classifier spend.
Deriving a distinct environment name from provider and alias makes ownership
explicit while keeping ADR-0002's environment-only rule. Resolving the name
instead of configuring it removes a way to point the stage at a chat variable.

**Project-scoped quota is the only honest capacity model.** Google limits apply
per project, not per key (ADR-0003). Accounting per alias would let two keys each
believe they had the full allowance and overshoot together; keying on the
dedicated project/model bucket and sharing counters makes extra aliases
redundancy only, matching the existing quota design.

**A dedicated no-billing project plus a runtime latch is defence in depth.** The
primary $0 guarantee is an account that cannot be billed. The latch protects
against misconfiguration or a provider response that contradicts free-tier
expectations, and it is deliberately sticky in memory so the router does not keep
calling a tier that may bill. Resetting only on restart is acceptable because
restart rechecks the first response and the project contract still holds.

**Verification before code prevents spending quota on guesses.** The preview API
schema and free-tier figures are third-party background until Google documents
them. Hardcoding them could produce invalid requests, wrong reservations or
misleading documentation. A blocking verification task with recorded sources and
date converts an assumption into an auditable fact, and a fail-closed gap record
avoids fabricating one.

**The extractor's type is the privacy control.** Filtering fields after building
a prompt relies on every future edits remembering the deny-list. Accepting only a
narrow shape containing the latest user text and bounded system excerpt ensures
earlier turns, tool outputs and files never reach the prompt builder. Skipping
oversized input rather than truncating avoids cutting a sensitive or
meaning-bearing clause silently, and the operator can raise the cap deliberately.

**Hashing is enough for cache identity and prevents a content store.** The cache
exists to avoid repeat calls in tool loops and retries, not to retain content.
Hashing canonical input plus version/provider/model gives correct cache identity
and TTL reuse while storing only numbers; no excerpt row exists to leak or expire
under a different policy. Monotonic TTL handling avoids extending a cache entry's
life by moving the wall clock.

**Reusing generic quota persistence avoids schema churn.** The quota-window table
already stores resource counts keyed by provider/model with dimensions taken from
configuration. A reserved advisory namespace keeps chat and advisory accounting
disjoint and lets restart restore advisory consumption without adding tables that
would need migrations (ADR-0014). Process-local cooldown/breaker is acceptable
because it is a best-effort protection, not a safety counter, and quota still
persists.

**Policy on a trusted header is proportionate and honestly bounded.** The
deployment is single-operator with no client authentication. A bounded header
matched to a configured list gives a simple opt-out per tool and for unlabeled
traffic without pretending to authenticate callers. Documenting spoofability is
required so it is not mistaken for an isolation boundary; real enforcement waits
for a client-auth feature.

**Fail-open to baseline is required by the milestone.** Routing must work when
the utility resource is unavailable. Converting any failure into a safe skip
reason, while recording it, preserves the user request and gives the operator the
data to diagnose without leaking provider text.

## 4. Alternatives Considered

**Reuse chat Google keys or the M6 key manager/secret store.** Rejected: consumes
chat quota, couples credential lifecycle and billing, and weakens the "no paid
fallback" guarantee. Dedicated derived env names keep the sources disjoint.

**Allow configuring arbitrary credential env names.** Rejected: an operator could
point at `GOOGLE_KEY_PRIMARY`, reintroducing shared credentials. Derived names
remove the footgun and are simpler to validate and document.

**Register the decision model as a chat provider or model.** Rejected: it would
appear in `/v1/models`, could be chosen by routing or explicit requests, and
would mix a classifier role with completion serving. The client protocol is small
and separate.

**Account advisory quota per alias or keep it in memory only.** Rejected:
per-alias overcounts shared project capacity; memory-only loses consumption on
restart and could overshoot free-tier limits.

**Add a new SQLite table for advisory usage/signals.** Rejected for M8: the
generic quota-window store handles the only durable state needed, and signal cache
deliberately does not persist. A new schema adds migration and retention work
without a requirement.

**Hardcode roadmap preview limits and endpoint shape.** Rejected: unverified
figures risk broken calls and non-$0 behavior. T136 records documented values
first; missing facts fail closed.

**Use an existing chat prompt or full conversation as classifier input.** Rejected:
sends unnecessary sensitive context and tool/file output to a third party. The
latest user text plus bounded system excerpt is sufficient for the v1 questions.

**Truncate oversized inputs silently.** Rejected: hides that the decision was
made on partial text and can misclassify; skipping makes the cap observable via a
safe reason.

**Persist excerpts or provider responses in the cache for debugging.** Rejected
by §9.1 and the privacy commitment; numeric signals and safe reasons are enough.

**Retry decision-model calls or fall back to a chat model as classifier.**
Rejected: retries multiply utility quota and latency; a chat model fallback would
spend chat capacity and remove provider independence. The amended Decision 1
fallback is narrower: no retry of the primary, exactly one attempt on the
provider's sibling decision model only when primary quota is exhausted, inside
the same isolated resource and credentials.

**Treat fallback quota as separate without verifying scope.** Rejected: if
Google's free-tier limit is shared per project, separate trackers would
double-count one allowance and overshoot. T136 must verify per-model vs shared
scope; shared dimensions use combined accounting and unverifiable scope disables
fallback.

**Per-request authentication for client disable.** Rejected as out of scope for
M8: there is no client authentication in the request plane. It is documented as a
trusted-plane policy label until such a feature exists.

## 5. Consequences

### Positive

- **Chat billing and quota are isolated by construction.** Advisory credentials,
  quota, cooldown, breaker and latch are separate, and the decision model never
  appears in chat surfaces.
- **$0 behavior is auditable and fail-closed.** Verified quota provenance,
  no-billing project rule, tier latch and no paid fallback leave no path to
  unexpected spend.
- **Sensitive context is minimized structurally**, capped and skipped rather than
  truncated, and never stored or logged.
- **Restart retains utility consumption without a schema change**, while cache
  and circuit state stay intentionally process-local.
- **The stage fails open to baseline** and cannot fail a user chat request.
- **The provider contract is primary-source verified** before code relies on it,
  making later maintenance and preview changes reviewable.

### Negative / Trade-offs

- **Operators must provision a separate Google project, key and env variables.**
  Enabling the stage is more setup than reusing a chat key, which is the point.
- **Preview API facts may change.** T136 records a date and sources, but Google
  can alter schema/limits; the client and docs will need maintenance and an
  updated verification.
- **One extra network call may add latency up to the configured timeout** (a
  second call only on the rare primary-quota-exhaustion path). Cache, breaker,
  quota gates, strict timeout and shadow-before-active reduce impact but do not
  eliminate it.
- **Fallback may add no capacity.** If Decision 2 and Decision 1 share one
  per-project limit, quota fallback cannot help; combined accounting prevents
  overshoot, and shadow `quota_fallback_used` evidence will show whether the
  chain ever succeeds.
- **Shadow and active mode both consume dedicated free-tier quota** and send a
  minimized excerpt to a third party. Operators can disable the block, disable
  clients or rely on cache; the cost is inherent to the feature.
- **Per-client disable is spoofable** on the trusted plane and cannot enforce
  isolation against a caller with header access until client auth exists.
- **Process-local cache/cooldown/breaker/latch reset on restart**, losing cache
  hits and re-probing a latched tier once; persisted quota still bounds spend.
- **Reserved quota rows share the generic table**, requiring explicit filtering
  in chat restore/statistics and tests so namespaces cannot collide.
- **Restart-time credential failure stops startup** when the block is configured;
  removing the block is the escape hatch, consistent with other opt-in config.
- **No provider diversity yet.** The protocol is provider-agnostic, but only the
  initial Google implementation is planned; other providers require their own
  verified contract and client implementation.

## 6. Verification

Discharged when:

1. With no `advisory` block, startup needs no advisory credential, constructs no
   advisory runtime and emits no advisory field or call; chat routing/logs match
   baseline.
2. Config tests reject unknown keys, bad/duplicate/over-cap aliases,
   placeholder/empty quota, malformed question sets and invalid ranges, and
   startup fails when a declared derived credential is missing; supplying only a
   chat-provider key does not satisfy it and sentinels never appear in dumps,
   logs or errors.
3. T136 has recorded primary-source verified endpoint/schema/limits/data-use
   facts and retrieval date (or a fail-closed gap), and tests/fixtures use those
   recorded values rather than roadmap figures.
4. Fake-transport tests prove one call with all questions and one shared excerpt
   per model attempt, response validation, timeout, no retry, exactly one
   fallback attempt on primary quota exhaustion and none on timeout/non-quota/
   invalid/tier failures, safe typed failures with no provider body,
   project-scoped shared quota across aliases per model (combined where the
   verified limit is shared), quota restore across restart, cooldown/breaker
   behavior, non-free-tier latch skipping all later calls, and absence of the
   decision models from `/v1/models` and chat selection.
5. Extractor tests prove latest-user/system-only extraction with sentinel absence
   of earlier turns, assistant/tool calls, tool outputs, tool declarations, files,
   images and unknown parts; missing text and oversized input skip with no call.
6. Cache tests prove hash-only storage (no excerpt), sensitivity to excerpt,
   question-set version/content and provider/model, TTL expiry not extendable by
   wall-clock changes, bounded eviction and tool-loop reuse without a second call.
7. Per-client disable tests prove exact case-sensitive matching, `unidentified`
   mapping/disable and no extraction, cache or call when disabled in both modes.
8. Failure-isolation tests over unary and streaming requests prove every skip
   reason returns baseline routing with unchanged status, chat quota, cooldown,
   fallback and provider state, and admin snapshot publication does not reset
   advisory cache/quota/breaker/latch.
9. Logs and `advisory` records are closed-schema and content-free; sentinel
   excerpt, credential and provider-error text never appear.
10. Shipped `config.yaml` has no `advisory` block, `.env.example`/compose treat
    advisory credentials as optional, privacy/operator docs record setup,
    limitations and how to disable, and `make check` / `make test-hermetic` are
    green without provider credentials.
