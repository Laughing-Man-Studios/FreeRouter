# Free LLM Router: System Specification & Product Roadmap

## 1. Project Goal

Build a personal, single-user service that behaves similarly to OpenRouter's `openrouter/free` model API: it exposes an OpenAI-compatible API, maintains a pool of API keys for providers that offer free model/API tiers, routes requests to eligible free models, tracks usage, and avoids unnecessary exhaustion of provider/model limits.

The immediate purpose is to use the service with the user's own applications, especially a local OpenHands instance. The long-term goal is an intelligent router that can inspect the requirements of a request, identify the models that are capable of satisfying them, account for remaining free-tier capacity and observed provider health, and select the cheapest eligible model expected to adequately complete the request rather than the highest-quality model or simply distributing work evenly. When this roadmap says "best", it means the cheapest model that will adequately complete the request.

### Core product principles

1. **Strictly $0 provider spend.** The router must never automatically fall back to paid capacity. When all eligible free capacity is exhausted, the request fails rather than incurring a charge.
2. **OpenAI compatibility first.** The public API should stay as close as practical to OpenAI conventions so applications such as OpenHands can use the router with minimal or no client-side changes.
3. **Incremental complexity.** MVP routing is intentionally simple. More sophisticated routing is introduced only after the basic proxy, key pooling, persistence, and quota tracking are reliable.
4. **Cheapest adequate model over distribution.** Future routing should prefer the lowest-cost model expected to adequately complete the request. A simple task should use a cheaper adequate model (for example, Muse Ember instead of Gemini Neon) to conserve token limits; paying extra quality the request does not need is not a goal, and neither is even distribution of requests across models.
5. **Provider adapters own provider quirks.** The internal architecture should normalize requests/responses while allowing each provider adapter to handle native API differences explicitly.
6. **No external services in MVP.** The first usable version should run as a single node with local persistence and no Redis, hosted database, queue, or other required external service.
7. **Private by default.** The MVP is intended for one user. Production-grade authentication, multi-tenancy, administration, and remote management are later milestones.
8. **Every provider must be evaluated for permitted usage.** A provider should only be enabled for pooled-key routing when the applicable provider terms and free-tier rules permit the intended usage pattern.

---

## 2. Supported Provider Strategy

The initial provider candidates identified for the project are:

- Google
- Mistral
- OpenRouter
- Groq
- Cerebras
- SambaNova
- Z.ai

### MVP providers

The first implementation will support:

- **Google**
- **Mistral**

These providers were selected as the initial adapters because they are already familiar to the user and provide a manageable starting point for validating the architecture.

The architecture should make adding the remaining providers an adapter/configuration exercise rather than a rewrite of the router core.

### Provider eligibility

Before enabling a provider in the active free-tier pool, document at least:

- supported models
- request/token limits relevant to routing
- reset/cooldown behavior
- supported request capabilities
- streaming support
- tool/function-calling support
- provider-specific request/response differences
- provider requirements or restrictions around API-key pooling

Exact provider quota values should be treated as configuration data and verified against current provider documentation rather than hard-coded assumptions in the routing engine.

---

## 3. Functional Specifications

### 3.1 Interface & Payload Normalization

#### MVP

- Expose an OpenAI-compatible API.
- Primary endpoint: `POST /v1/chat/completions`.
- Accept standard OpenAI-style request structures, beginning with the subset needed by the first supported providers and OpenHands.
- Translate normalized requests into provider-native formats through provider adapters.
- Normalize successful provider responses back into an OpenAI-compatible response.
- Return provider failures as normalized OpenAI-style errors where practical.
- Keep provider/model identifiers internally unambiguous even if the external representation remains close to OpenAI conventions.

#### Early follow-up

- Add `GET /v1/models`.
- Use it to expose the currently configured/available free models so compatible clients and tools can discover them.
- Continue to keep the primary API surface OpenAI-standard rather than introducing router-specific request syntax prematurely.

#### Later

Expand the compatibility surface only as needed:

- richer OpenAI request parameters
- tool calling
- structured outputs / JSON behavior where applicable
- additional OpenAI-compatible endpoints as justified by real use cases

Do not build a broad compatibility layer for every OpenAI feature before the project has a concrete need for it.

---

### 3.2 Model & Provider Identity

Internally, every model should be represented by an unambiguous provider/model identity.

Recommended conceptual form:

```text
provider/model
```

Examples:

```text
google/<provider-model-id>
mistral/<provider-model-id>
```

The external API should remain as close as practical to OpenAI conventions. Initially, callers select an exact model. A future virtual model name such as `free` may be introduced later to grant the router permission to choose the model automatically.

The important semantic distinction should remain:

```text
Explicit model
    = honor the requested model; only use another model when the configured fallback policy explicitly permits it.

Router-controlled model
    = choose the best eligible model according to routing policy.
```

---

### 3.3 `/v1/models`

Include `GET /v1/models` early because the implementation is expected to be small and it may improve compatibility with tools that discover available models.

The initial response can be generated directly from configuration/model-registry state; it does not need dynamic provider discovery.

---

### 3.4 Key Pooling & Selection

Maintain an internal pool of API keys per provider/model.

For MVP:

- The user supplies and operates the keys.
- The system is single-user.
- The initial target is two pooled keys total, approximately one key for each MVP provider.
- Multiple keys for the same provider/model must be supported by the architecture even though the first test deployment may only have one key per provider.
- Key state is local and persisted.
- Key selection uses a simple deterministic strategy such as LRU among eligible keys.
- A key in cooldown/exhausted state is excluded from selection.

The key manager should be independent of the eventual intelligent model-selection engine so the two concerns can evolve separately.

---

### 3.5 Quota Awareness & Usage Tracking

The core purpose of quota tracking is not simply analytics; it is to proactively avoid wasting free-tier capacity and reduce unnecessary 429 responses.

#### MVP quota model: Level 1

Start with a small, static set of dimensions appropriate to Google and Mistral, such as:

- requests within a configured time window
- tokens within a configured time window where the provider exposes meaningful token limits
- daily/request-count limits where applicable
- cooldown state

The quota engine should use a generic internal representation so that additional dimensions can be added later without rewriting the routing engine.

#### Reservation flow

Use a simple pre-dispatch reservation pattern:

```text
Incoming request
    ↓
Estimate request token usage
    ↓
Find eligible provider/model/key
    ↓
Reserve estimated quota
    ↓
Dispatch request
    ↓
Record actual outcome/usage
    ↓
Reconcile estimate with actual usage when available
```

The MVP algorithm should be deliberately simple. It does not need exact provider accounting and may tolerate small estimation error in exchange for low implementation complexity.

#### Future quota intelligence

Progressively move toward:

- provider-specific reset windows
- provider response headers and metadata
- observed 429/reset behavior
- more precise token accounting
- adaptive estimates of remaining quota
- provider/model-specific quota dimensions
- proactive selection based on remaining capacity rather than only cooldown state

---

### 3.6 Context Limits & Payload Management

Context awareness should evolve in stages.

#### 3.6 Early implementation

- Maintain configured context-window metadata per model.
- Estimate incoming request size before dispatch.
- Do not send a request to a model that is known to be incapable of accepting it.
- Return a clear error if no eligible configured model can satisfy the request.

#### 3.6 Later

- Route oversized requests to a compatible larger-context model when routing policy allows model substitution.
- Add more sophisticated message truncation only after there is evidence it is useful.
- Preserve system instructions and recent user context when truncation is eventually implemented.

The router should not silently truncate user content in MVP. Model substitution or a clear error is preferable until truncation semantics have been deliberately designed and tested.

---

### 3.7 Capability Matching

The initial intelligent-routing foundation should be rules-based and capability-aware, not LLM-based.

Candidate capabilities include:

- context-window size
- streaming
- tool calling
- vision/multimodal input
- structured output support
- other request features required by supported applications

The selection process should first eliminate models that cannot satisfy hard requirements, then compare the remaining eligible models according to routing policy.

For example:

```text
Request includes tools
    ↓
remove models without tool support
    ↓
Request requires 64k context
    ↓
remove models below 64k
    ↓
Evaluate remaining models by quality/quota policy
```

---

### 3.8 Client Model Selection

#### 3.8 MVP

Clients explicitly select a model.

Example conceptually:

```json
{
  "model": "google/<model-id>",
  "messages": [ ... ]
}
```

The router does not yet attempt to understand the task or select among models automatically.

#### 3.8 Later

Add a router-controlled model option, conceptually:

```text
model = "free"
```

This gives the router permission to choose the best currently eligible model.

Keep routing policy out of the primary OpenAI-compatible request schema initially. Routing policy should begin in configuration and later become manageable through an Administrative API/UI.

---

### 3.9 Routing Policy

The eventual routing engine should optimize first for the **cheapest model that will adequately complete the request** while satisfying all hard constraints. "Best" in this roadmap means cheapest adequate, not highest quality available. A model is adequate when it satisfies the request's structural and capability requirements and is expected to complete it to an acceptable standard; among adequate candidates, lower relative free-tier quota/token consumption wins.

The rough priority is:

1. **Free/quota availability is a hard constraint.** A model with no usable free capacity cannot be selected.
2. **Capability fit and adequacy are required.** Context size, required request features and enough expected capability/quality to complete the request must be satisfied. Coding and reasoning ability are dimensions of adequacy when a request needs them, not unconditional goals.
3. **Cost/quota efficiency is the primary optimization among adequate candidates.** Prefer the candidate that consumes the least relative free-tier quota/token capacity against configured limits. For example, a relatively simple task should select Muse Ember over Gemini Neon when Muse Ember is adequate and significantly cheaper against the configured token limits.
4. **Tool capability matters** because OpenHands uses tools heavily (and is a hard requirement when tools are present).
5. **Reliability and provider health matter.** Recent failures should affect eligibility or scoring.
6. **Latency matters, but is intentionally lower priority.** The project prefers an adequate, quota-efficient answer to a faster inadequate one.

### Configurable weighting system

The model-selection algorithm should support configurable weights/priors for dimensions such as adequacy capability (quality), relative quota/token cost, tool support, reliability and latency:

```yaml
routing:
  weights:
    quality: 0.30       # capability/adequacy
    cost: 0.40          # relative free-tier quota/token cost (lower is cheaper)
    tool_support: 0.15
    reliability: 0.10
    latency: 0.05
```

These values are illustrative only. The actual defaults and schema are established by the milestone specifications (M4/M5 static scoring; M8 adds the cost-aware advisory policy).

The score should only be calculated among models that satisfy all hard requirements and have usable free capacity.

### Selection behavior

Prefer the same cheapest-adequate model while it remains eligible and adequate rather than deliberately distributing requests evenly.

Conceptually:

```text
Choose cheapest eligible model expected to adequately complete the request
        ↓
keep using it while it stays adequate and cost-preferred and free capacity remains
        ↓
request demand rises, quota becomes unavailable, or eligibility changes
        ↓
select next-cheapest adequate eligible model
```

This means the router intentionally concentrates traffic on the preferred cheapest-adequate model until a hard constraint or request requirement forces a change.

---

### 3.10 Error Handling & Failover

#### 3.10 MVP

Keep failover intentionally simple.

Basic policy:

- `429` / quota-related response → mark key cooling and try the next eligible key/model according to configured fallback rules.
- Selected transient `5xx` response → simple retry/failover according to configured retry budget.
- General `4xx` request errors → do not blindly retry the same payload across providers.
- Unsupported/malformed requests should fail before dispatch when the router can identify the problem locally.
- If no eligible free option remains, return a normalized error rather than wait in a queue.

The MVP should not implement an elaborate cascade engine.

#### 3.10 Later

Add:

- provider-specific status/error classification
- Retry-After interpretation
- provider-specific reset behavior
- smarter alternative-model selection
- retry budgets based on elapsed time/attempt count
- health scoring
- more sophisticated streaming recovery

---

### 3.11 Streaming

Streaming is desirable early because it improves practical usability with OpenHands and other interactive clients.

For the first implementation:

- Support normalized OpenAI-style streaming where the selected provider can support it.
- Translate provider-native streaming chunks to OpenAI-compatible SSE chunks.
- Track quota/usage as accurately as the provider integration permits.

### MVP streaming failure policy

Fail fast once a streaming response has begun.

Do not attempt transparent cross-provider replay after partial content has already been delivered. Later phases may explore more sophisticated recovery mechanisms.

---

### 3.12 Tool Calling

Tool calling is **not an MVP requirement**, but it should be added shortly afterward because it is important to the intended OpenHands workflow.

The provider adapter architecture should therefore avoid making tool support impossible to add later.

Eventually, tool support should become a hard capability requirement during model selection:

```text
Request requires tools
    ↓
Only models with compatible tool support remain eligible
```

---

### 3.13 Client Management

#### 3.13 MVP

- Single trusted user.
- No client authentication layer is required beyond whatever network-level protection is used for the private deployment.
- No multi-tenant accounting.
- No internal client API-key issuance.
- No client-facing rate-limit management.

Do not expose the service publicly without adding an authentication/security layer later.

#### 3.13 Later

- internal client API keys
- per-client rate limits
- usage attribution
- RBAC
- tenant isolation
- administrative controls

---

### 3.14 Persistence

The MVP must have persistent local state so a restart does not immediately reset all quota accounting.

Persist enough information to reconstruct recent usage and key availability, including conceptually:

```text
provider
model
key identity/reference
last request time
cooldown_until
request counts
estimated/actual token counts when available
error counts
status
quota-window timestamps
```

The MVP should use exactly one local persistence implementation and no external persistence service.

An external persistence dependency may be introduced in a later phase. The specific technology should be selected after real usage patterns and requirements are known rather than prematurely locking the design to Redis.

---

### 3.15 Configuration & Secrets

#### 3.15 MVP

Use `config.yaml` for configuration.

API keys should be referenced from environment variables or another mechanism that avoids committing secrets directly to source control. The configuration can define provider/model metadata and quota estimates while secret values remain outside version-controlled configuration.

Example conceptual structure:

```yaml
providers:
  google:
    enabled: true
    keys:
      - ${GOOGLE_KEY_1}
    models:
      - id: <provider-model-id>
        context_window: <configured-value>
        capabilities:
          streaming: true
          tools: false
        quotas:
          rpm: <configured-value>
          tpm: <configured-value>
          rpd: <configured-value>

  mistral:
    enabled: true
    keys:
      - ${MISTRAL_KEY_1}
```

For MVP, configuration changes may require a restart.

#### 3.15 Later

- encrypted persistent API-key storage
- Administrative API for key management
- Web UI for key management
- reduced reliance on manually edited files
- eventual single-container deployment driven primarily by environment variables and managed persistent state

---

### 3.16 Logging & Observability

The service should support both structured operational logging and optional detailed debug logging from MVP.

#### Structured application logs

Include fields such as:

```text
request_id
provider
model
key reference
routing decision
selection reason
estimated tokens
attempt number
HTTP status
latency
cooldown state
error category
```

#### Debug request/response logging

Provide configurable debug-level logging of request/response information for development and troubleshooting.

Prompt and completion content should not be persisted or logged at normal levels.

A future Admin UI should make routing decisions and key health understandable without requiring users to parse raw logs.

---

## 4. Non-Functional Requirements

### MVP requirements

- Single-node deployment.
- Docker-based deployment.
- No required external services.
- Local persistent state.
- OpenAI-compatible API.
- Initial support for Google and Mistral.
- Two-key target deployment: approximately one key per provider.
- Exact model selection.
- Simple key pooling and LRU selection.
- Static quota estimates.
- Conservative cooldowns.
- Simple failover.
- Unit tests included in MVP.
- Manual integration testing initially.
- Routing overhead target: **<500 ms** for the simple MVP decision path.
- MVP success criterion: **≥80% successful requests** under realistic free-tier/provider availability during early testing. *(Raised from an initial ~50% figure at `m0.0.0`. M0 measured ~50–60% with a single key and no retry, against provider header latency spanning 482 ms–5364 ms — a baseline that already met the old figure. With key pooling, quota awareness, and failover in M1, the target rises. This remains a milestone target, not a long-term service-level objective; the achieved rate is measured at the M1 close-out and informs M2's priorities.)*

### Long-term qualities

The architecture should be able to grow toward:

- many keys per provider/model
- many providers
- capability-aware routing
- quota-aware routing
- model-quality scoring
- adaptive performance learning
- streaming and robust tool calling
- encrypted secret storage
- external persistence
- Administrative API
- Web UI
- multi-user support
- streamlined provider onboarding

---

## 5. Technical Roadmap

The roadmap is intentionally milestone-driven. Each milestone should leave the service in a usable state rather than requiring a large “big bang” release.

```text
M0  Technical Prototype
 |  HTTP ingress + one adapter + one model + basic response normalization
 v
M1  MVP OpenAI-Compatible Proxy
 |  Google + Mistral + exact model selection + key pools + basic failover
 v
M2  Persistent & Interactive MVP
 |  local persistence + quota tracking + /v1/models + streaming
 v
M3  Capability-Aware Router
 |  context/capability filtering + configurable model selection policies
 v
M4  Quality-First Free Router
 |  weighted scoring + quota-aware model fallback + explainable decisions
 v
M5  Adaptive Router
 |  observed provider performance + dynamic quality/reliability estimates
 v
M6  Managed Router
 |  encrypted keys + Admin API + external persistence + Web UI
 v
M7  Extensible Provider Platform
 |  streamlined provider onboarding + expanded provider/model ecosystem
 v
M8  Decision-Model Advisory Routing
 |  optional decision-model signals (Gemini Decision 2, falling back to Gemini Decision 1 on quota exhaustion) feeding the scoring step
```

The schedule is intentionally loose. A reasonable working expectation is roughly **three times** the duration suggested by a typical weekend/1–2-week/1-month progression. That translates to a roughly three-month development horizon for the sequence, but milestones should be allowed to move based on actual complexity and available personal development time.

---

## Milestone 0: Technical Prototype

### Milestone 0: Objective

Prove that the core abstraction works with the minimum amount of code.

### Milestone 0: Deliverables

- Select implementation stack.
- Create basic project structure.
- Implement OpenAI-compatible HTTP ingress.
- Implement internal normalized request/response types.
- Implement one Google adapter.
- Send one known request to one model and normalize the response.
- Add configuration loading from `config.yaml`.
- Add basic structured logs.
- Create the first unit-test suite around normalization and configuration.
- Establish Docker development/runtime workflow.

### Explicit non-goals

- intelligent routing
- persistent quota accounting
- multi-key pooling beyond the simplest abstraction
- advanced retries
- tool calling
- authentication
- UI

### Milestone 0: Exit criteria

A local OpenAI-compatible client can send one chat-completion request through the router to Google and receive a normalized response.

---

## Milestone 1: MVP OpenAI-Compatible Proxy

### Milestone 1: Objective

Create the smallest genuinely useful version of the service.

### Milestone 1: Deliverables

- Google adapter.
- Mistral adapter.
- Provider/model identity registry.
- Multiple API-key support per provider/model.
- Initial two-key deployment support.
- Exact model selection through the standard `model` field.
- Simple LRU key selection.
- In-process concurrency control around key selection/reservation.
- Simple quota counters based on static configured limits.
- Conservative cooldown state.
- Basic `429` handling.
- Basic `5xx` handling.
- Do not blindly retry ordinary `4xx` errors.
- Normalized OpenAI-style errors.
- Structured application logging.
- Debug request/response logging.
- Unit tests for routing, key selection, cooldown, and error behavior.
- Docker deployment.

### MVP routing model

```text
Client
  ↓
OpenAI-compatible endpoint
  ↓
Validate/normalize request
  ↓
Explicit provider/model
  ↓
Eligible key pool
  ↓
LRU selection
  ↓
Quota reservation
  ↓
Provider adapter
  ↓
Normalized response
```

### Milestone 1: Exit criteria

The service can reliably pass requests between OpenHands/another OpenAI-compatible client and Google/Mistral while selecting among configured keys and avoiding obviously unavailable keys.

*Added at M1 planning (`specs/002-mvp-openai-proxy`): the achieved success rate must also be **measured and recorded** against the ≥80% MVP criterion, with the measurement conditions stated. A measured rate materially below target is treated as information informing M2's priorities, not as milestone failure — but it must never be left unmeasured.*

*Added 2026-10-12, after measured free-tier limits were obtained: "conditions stated" explicitly includes **request volume**, total and per model per day. A success rate is uninterpretable without it — measured against `gemini-3.5-flash-lite`'s 500 RPD, a 60% rate at 40 requests/day and a 60% rate at 600 requests/day are different findings. Above the daily ceiling the shortfall is partly provider capacity rather than router defect, and the two must not be conflated by the reader. The full recording requirement lives in `specs/002-mvp-openai-proxy/spec.md` § *Measuring the success rate*.*

---

## Milestone 2: Persistent & Interactive MVP

### Milestone 2: Objective

Make the MVP practical for repeated local use and early OpenHands testing.

### Milestone 2: Deliverables

- Local persistent state using one implementation only.
- Restore recent usage/cooldown state after restart.
- More complete quota-window accounting.
- Token estimation before dispatch.
- Simple estimated-vs-actual quota reconciliation when usage is available.
- `GET /v1/models`.
- OpenAI-compatible streaming support where supported by the provider adapters.
- Streaming translation to SSE.
- Streaming fail-fast behavior after stream start.
- Improved provider error classification.
- Manual integration-testing matrix covering success and failure cases.

### OpenHands objective

Begin using the router with the local OpenHands instance as an actual workload as early as practical.

Tool calling remains outside the MVP boundary but should be the next compatibility feature after streaming.

> **Amended 2026-10-19: the OpenHands objective is deferred to Milestone 3.** M2's
> planning found the objective structurally unreachable within this milestone, not
> merely effortful: OpenHands is an agentic client that acts by issuing tool calls,
> so streaming and `/v1/models` support *conversational* use but not agentic use —
> and tool calling is outside this milestone's boundary by the paragraph above.
>
> M2 delivers the capabilities the objective needs — streaming and model
> discovery — and does not claim the workload. The objective moves to M3, where
> capability-aware routing and tool support converge. The full reasoning is
> recorded in `specs/003-persistent-interactive-mvp/spec.md` § *Clarifications
> Recorded* (A1).

**Amended 2026-11-03: the convergence assumed above did not happen, so the
objective moves again, to Milestone 4.** M3's planning scoped capability
*awareness* — the schema, local requirement detection and hard-requirement
filtering — and found that the four M3 issues contain no adapter work. Neither
adapter forwards `tools`; the ingress boundary discards the field before
dispatch. A capability filter that declared tool support without that
pass-through would pass a tools request to an adapter that strips it, which is
the silent degradation CONSTITUTION §7.1 names first.

M3 therefore **refuses** tool, vision and structured-output requests rather than
serving them, and declares no model able to serve them. OpenHands stays
unreachable, and the objective is carried to Milestone 4 alongside the
pass-through work it actually needs. The reasoning is recorded in
`specs/004-capability-aware-router/spec.md` § *Clarifications Recorded* (C5) and
ADR-0009.

### Milestone 2: Exit criteria

The router survives a restart without immediately losing its quota state and can serve interactive OpenHands workloads with streaming where supported.

> **Amended 2026-10-19, with the OpenHands objective above:** the second clause is
> **deferred to Milestone 3** and is not met or claimed by M2. M2's exit criteria
> are: the router survives a restart without immediately losing its quota state,
> and it supports streaming and model discovery where the provider supports them.

**Amended 2026-11-03:** the deferred clause is now carried by **Milestone 4**, for
the reasons given under the OpenHands objective above. It is not met or claimed by
M3 either.

---

## Milestone 3: Capability-Aware Router

### Milestone 3: Objective

Move from “send this exact model a request” toward “select from models that can actually satisfy this request.”

### Milestone 3: Deliverables

- Expand model registry metadata.
- Configurable context-window metadata.
- Capability metadata such as streaming, tools, vision, and structured-output support where relevant.
- Local request capability detection.
- Hard requirement filtering.
- Large-context candidate selection.
- Configurable fallback model relationships.
- No LLM-based request classifier.
- No automatic paid routing.

> **Amended 2026-11-03: "large-context candidate selection" is opt-in, and
> capability metadata is awareness, not capability.** Two clarifications were
> needed before implementation, both recorded in
> `specs/004-capability-aware-router/spec.md`:
>
> - **Selection is opt-in per model** (C1). CONSTITUTION §7.2 prohibits
>   cross-model fallback for an explicitly requested model, so substitution
>   happens only where a model declares `fallback_models`, and never on a rate
>   limit. Absent that declaration the router refuses the request. The
>   deliverable is therefore *configurable* large-context selection, not
>   automatic selection.
> - **Declared capabilities must be servable** (C5). M3 filters on tools, vision
>   and structured output, but no adapter forwards them, so no model is declared
>   able to serve them and those requests are refused. The deliverables above
>   describe the metadata and the filter; they do not promise adapter
>   pass-through, which is Milestone 4's work.

### Example selection flow

```text
Request
  ↓
Determine hard requirements
  ↓
Remove incompatible models
  ↓
Remove models without usable free quota
  ↓
Rank remaining candidates
```

### Milestone 3: Exit criteria

A request is never deliberately sent to a model that the local registry already knows cannot satisfy its hard requirements.

> **Amended 2026-11-03: this criterion is met by M3; the OpenHands objective is
> not.** The two are separate claims and the milestone report keeps them
> separate. A request needing tools, vision or schema-constrained output is
> refused locally with a `400` naming the requirement, so nothing is dispatched
> to a model known incapable — that is this criterion. Serving such a request
> requires adapter pass-through, which M3 does not build and Milestone 4
> carries.

---

## Milestone 4: Quality-First Free Router

> **Amended 2026-12-30:** The global definition of "best" is now *cheapest
> model that adequately completes the request* (§3.9, CONSTITUTION §2.4). The
> M4 static quality-first scoring remains the compatibility baseline used when
> the M8 advisory stage is absent, disabled or skipped; M8 introduces the
> cost-aware cheapest-adequate default policy and quality-first becomes an
> explicit opt-in. The M4 milestone name and historical deliverables are
> retained.

### Milestone 4: Objective

Introduce the first true `model = free` style routing behavior.

### Milestone 4: Deliverables

- Router-controlled virtual model option.
- Configurable routing-policy weights.
- Quality-first model scoring.
- Quota availability as a hard constraint.
- Reliability/health as a scoring dimension or eligibility filter.
- Tool support as a strongly weighted requirement.
- **Tool, vision and structured-output pass-through in both adapters**, including
  streaming `tool_calls` deltas and the `tool_calls` finish reason.
- **Capability-declared serving**: a model may declare `supports_tools`,
  `supports_vision` and `supports_json_schema` as `true` only once its adapter
  forwards them, so the M3 filter admits the request instead of refusing it.
- Context fit as a hard constraint.
- Latency as a deliberately low-weight factor.
- Stable selection of the current best model while its free capacity remains available.
- Fall to the next-best model when the preferred model becomes unavailable.
- Explainable routing decisions in logs.

> **Amended 2026-11-03: the pass-through items above arrive from Milestone 3, and
> with them the OpenHands objective carried since Milestone 2.** M3 detects tool,
> vision and structured-output requirements and refuses them because no adapter
> forwards those fields; making them servable is adapter work, not routing work,
> and it belongs with the milestone that has the reason to do it. Once forwarding
> exists, the M3 capability schema admits these requests without a schema change —
> the metadata, the filter and the refusal contract are already built. See
> `specs/004-capability-aware-router/spec.md` § *Clarifications Recorded* (C5) and
> `tasks.md` § *Carried Into M4*.

### OpenHands objective (carried from Milestone 2)

Begin using the router with the local OpenHands instance as an actual workload.

This objective was set in Milestone 2 and deferred twice — from M2 to M3 by the
amendment there, and from M3 to M4 here. It is satisfied when an agentic OpenHands
run completes through the router: tool calls forwarded, `tool_calls` results
returned, a multi-turn loop that terminates on its own terms.

### Illustrative routing sequence

```text
model = free
   ↓
identify request requirements
   ↓
filter incompatible models
   ↓
filter exhausted/cooling models
   ↓
score remaining models
   ↓
choose cheapest adequate candidate (M4 baseline: highest-quality qualifying candidate)
```

### Milestone 4: Exit criteria

The router can choose a free model without the client having to name the provider/model explicitly, while keeping the decision understandable from structured logs.

---

## Milestone 5: Adaptive Router

### Milestone 5: Objective

Move from static model metadata toward a router that learns from observed runtime behavior.

### Milestone 5: Deliverables

- Record provider/model latency.
- Track observed success/failure rates.
- Track tool-call success/failure behavior where supported.
- Track quota prediction accuracy.
- Update reliability/availability estimates over time.
- Explore dynamic model quality estimates.
- Experiment with adaptive routing policies.
- Preserve hard $0 constraint.
- Preserve explainability of major routing decisions.

### Separate research/brainstorming topic

Design an adaptive learning system that can estimate model performance from real workloads without unnecessarily consuming free-tier quota.

This should be treated as a separate design exercise before implementation because the user wants to brainstorm the best approach for learning from outcomes.

Potential future approaches may include rules, statistical scoring, contextual bandits, or machine-learning techniques, but no specific approach is mandated by this roadmap yet.

### Performance consideration

As routing becomes more sophisticated, the routing-overhead target may be relaxed beyond the MVP's `<500 ms` target when the additional computation produces meaningful quality improvements.

---

## Milestone 6: Managed Router

### Milestone 6: Objective

Convert the personal router into a maintainable managed service without changing its core routing concepts.

### Milestone 6: Deliverables

- Encrypted persistent storage for provider API keys.
- Administrative API.
- Key lifecycle management.
- Provider/model configuration management.
- Routing-policy management.
- Quota configuration management.
- Health/status inspection.
- Admin audit logging.
- External persistence dependency selected and introduced based on demonstrated requirements.
- Ability to manage configuration without editing files directly.
- Single-container deployment model driven primarily by environment variables and persistent storage where practical.

### Persistence technology decision

Do not commit to Redis as a requirement in advance.

The original roadmap proposed Redis in Phase 3; this revised roadmap intentionally defers the choice so the project can first determine what the persistent state actually requires in a single-node application. fileciteturn0file0L62-L66

Candidate technologies can be evaluated later based on:

- persistence semantics
- concurrency requirements
- operational simplicity
- container deployment model
- migration tooling
- performance
- backup/recovery needs
- compatibility with the Admin API/UI

---

## Milestone 7: Web UI & Provider Platform

### Milestone 7: Objective

Make provider/model administration and future provider expansion substantially easier.

### Milestone 7: Deliverables

- Web UI backed by the Admin API.
- Key management screens.
- Provider/model registry management.
- Routing policy editor.
- Quota/cooldown visibility.
- Routing decision explorer.
- Request and provider health analytics.
- Provider adapter health tests.
- Streamlined process for adding a new provider.
- Provider capability templates.
- Provider-specific quota/reset configuration.
- Optional guided provider onboarding.

### Automatic provider onboarding

Treat automatic or highly streamlined onboarding as a long-term convenience feature rather than an MVP capability.

A possible future workflow:

```text
Add provider
   ↓
enter credentials
   ↓
discover available models where supported
   ↓
load/confirm capabilities
   ↓
load/confirm free-tier limits
   ↓
validate adapter health
   ↓
enable provider/model(s)
```

The precise level of automation depends on what each provider exposes reliably.

---

## Milestone 8: Decision-Model Advisory Routing

> **Added 2026-11-24.** Milestones 3–5 deliberately keep request analysis
> rules-based (§3.7; Milestone 3 non-goal: *no LLM-based request classifier*).
> This milestone adds an optional model-based signal as a later layer on top of
> that foundation. It does not replace the rules, the hard constraints, or the
> Milestone 4 scoring.

### Milestone 8: Objective

Add an optional, advisory stage to the `model = free` routing decision in which a
fast decision model, initially Google's Gemini Decision 2 (`gemini-decision-2`),
answers a small fixed set of questions about the request (task type, difficulty,
with Gemini Decision 1 (`gemini-decision-1`) as fallback used only when Decision 2 quota is exhausted),
need for deep reasoning). Those answers adjust how already-eligible candidates are
scored so the default policy selects the **cheapest eligible model expected to
adequately complete the request** — for example, Muse Ember over Gemini Neon for a
simple task when it is cheaper against token limits. They never decide
eligibility.

Whenever the advisory stage is disabled, skipped, or unavailable, the router must
behave exactly as it did at the end of Milestone 4.

### Background: the decision model

A decision model scores predefined options in a single forward pass and returns
probabilities and confidence values instead of generated text, with no output
tokens. Gemini Decision 1 was released on 2026-11-11 alongside the Gemini Decisions
API, which is in preview. M8 uses Gemini Decision 2 as the primary model and
Gemini Decision 1 only as fallback when Decision 2 quota is exhausted; whether
their free-tier limits are separate per model or shared per project must be
verified before implementation (a shared limit creates no extra capacity).

The following figures come from launch coverage and third-party guides, not from
Google's own reference pages. **Verify them against Google's pricing and rate-limit
pages before implementation:**

- Latency of roughly 150–250 ms end to end.
- A free tier needing no billing account, listed at 200 requests/minute, 50,000
  tokens/minute and 10,000 requests/day, applied **per project, not per key**.
- Free-tier content may be used to improve Google's products.
- Preview models can be throttled more heavily than stable ones.

### Prerequisites

- Milestone 4 (weighted scoring and explainable routing logs) is required.
- Milestone 5 outcome tracking (success/failure, tool-call success) is strongly
  recommended, because the shadow-mode evaluation below depends on it. Without it,
  evaluation falls back to manual log review.

### Milestone 8: Deliverables

- **Decision-model client**, separate from the chat-completion provider adapters
  and isolated behind a provider-agnostic interface so the specific model or API
  can change while it is in preview.
- **Utility resource, not a routing candidate.** The decision model is registered
  with its own key pool, quota counters and cooldown handling, but it never
  appears in `/v1/models` and is never selected to answer a chat request.
- **Versioned question set**, defined in configuration, sent in a single call that
  shares one input across all questions. Initial candidates:
  - task type (coding, agentic tool use, chat/summarization, extraction, other)
  - difficulty on a 1–5 scale
  - whether deep reasoning is needed
- **Input minimization.** Send a trimmed excerpt (for example the latest user turn
  plus a short system-prompt summary) rather than the full payload. Apply a
  configurable size cap, skip the call above it, and exclude tool outputs and file
  contents by default.
- **Invocation policy.** Call the decision model only when more than one candidate
  remains after the hard filters (capability, context fit, quota/cooldown). For
  agentic clients such as OpenHands, classify once per user turn or session, not on
  every step of a tool loop. Cache signals by input hash with a TTL.
- **Bounded influence on scoring.** Signals adjust the configured weights among
  eligible candidates only (for example, the weight on quality/adequacy scales up
  with predicted difficulty while the weight on relative quota/token cost rises
  for simple requests, selecting the cheapest adequate model). A signal can
  reorder candidates but can never admit an ineligible one. Maximum adjustment is
  configurable. Models carry an operator-declared relative quota/token cost prior
  (not a dollar price) used by the default `cheapest_adequate` selection policy;
  `quality_first` is an explicit opt-in policy.
- **Graceful degradation.** A timeout, non-quota error, cooldown or exhausted
  decision quota skips the stage and routes with plain Milestone 4 scoring. A
  decision-model failure never fails the user's request. A simple circuit breaker
  stops repeated calls while it is unhealthy. Primary (Gemini Decision 2) quota
  exhaustion — local gate or typed quota/rate-limit error — attempts the
  fallback model (Gemini Decision 1) at most once for that request; other failures
  do not trigger fallback.
- **Strict $0 enforcement.** Use a dedicated Google project with no billing account
  attached. If usage ever indicates a non-free tier, fail closed by disabling the
  advisory stage. There is no paid fallback. Decision-model quota is tracked per
  project and per decision model (`quota` for the primary, `fallback_quota` for
  the fallback), so additional keys in the same project are not counted as
  additional capacity and a shared provider limit is never double-counted.
- **Privacy controls.** The advisory stage is opt-in per deployment and off by
  default, because it sends prompt excerpts to a third party even when the request
  is then routed to a different provider. It can be disabled per client, and the
  behavior is documented alongside §8.
- **Explainable decisions.** Routing logs record the questions asked, the returned
  probabilities/confidence, whether the signals were applied, the resulting
  adequacy/cost score adjustments, baseline versus hypothetical selection, the
  decision model used and whether quota fallback was used, the latency, and the
  skip reason when the stage did not run.
- **Shadow mode.** The stage can run in observe-only mode: signals and the
  hypothetical choice are logged, but routing is unchanged.

### Routing sequence with the advisory stage

```text
model = free
   ↓
identify request requirements (rules)
   ↓
filter incompatible models            [deterministic]
   ↓
filter exhausted/cooling models       [deterministic]
   ↓
more than one candidate, advisory enabled,
decision quota available, input within size cap?
   ├─ no  → score with default weights
   └─ yes → decision-model call → task / difficulty / reasoning signals
                ↓
         adjust weights (bounded, including relative cost) and score remaining models
   ↓
choose cheapest adequate eligible candidate (sticky while eligible/adequate)
```

### Design decision resolved in this milestone (2026-12-30)

§3.9 now defines "best" as the cheapest model that will adequately complete the
request (CONSTITUTION §2.4 amended accordingly). The policy is exposed as
`advisory.selection_policy`:

1. **`cheapest_adequate` (default).** Signals may adjust scoring across eligible
   candidates so simple requests are steered toward cheaper models that still
   complete adequately, conserving scarce token/quota capacity of stronger models.
2. **`quality_first` (explicit opt-in).** Preserves the earlier quality-first
   concentration behavior: signals only reorder near-ties and cost weighting is
   ignored.

Both policies keep deterministic eligibility, tie-breaking and opt-in promotion;
the default is `cheapest_adequate` and changing it silently is not allowed.

### Rollout and promotion criteria

1. Run in shadow mode against real workloads, including OpenHands runs.
2. Compare the advisory stage's hypothetical choices with the baseline and with
   observed outcomes (request success, tool-call success, retries) and relative
   free-tier quota/token consumption.
3. Define the promotion criteria at the start of the milestone. For example:
   advisory-influenced selections show no adequacy/outcome regression and reduce
   quota/token consumption versus baseline while staying within the free-tier
   budget.
4. Enable influence on routing only after those criteria are met.

### Exploratory follow-on (optional)

Evaluate using the same decision model with rubric-style questions to score a
sample of responses, as input to the dynamic quality estimates explored in
Milestone 5. This is off by default, quota-guarded, and subject to the same privacy
controls, because it would send model outputs to a third party.

### Explicit non-goals (advisory stage)

- The decision model never determines eligibility, quota availability, capability
  fit or context fit.
- The decision model is never used to answer chat requests.
- No paid usage and no automatic paid fallback.
- No dependence on a single decision provider: the router must work without it.

### Milestone 8: Exit criteria

With the advisory stage enabled, the router uses decision-model signals to adjust
scoring among eligible candidates so the default policy selects the cheapest
adequate model, and every such decision is understandable from structured logs.
With the stage disabled or unavailable, routing is identical to Milestone 4. The
stage has completed a shadow-mode evaluation against the agreed promotion criteria
(including no adequacy/outcome regression and reduced quota/token consumption),
operates within the free-tier limits, and the selection policy has been explicitly
chosen and documented with `cheapest_adequate` as the default and `quality_first`
as explicit opt-in.

---

## 6. Data & Fallback Flow Matrix

| Event / Trigger | MVP Action | Later Enhancement | Terminal Action |
| --- | --- | --- | --- |
| Incoming exact-model request | Validate, select eligible key, reserve quota, dispatch | Capability-aware model selection | Return normalized error if no eligible key/model |
| Incoming router-controlled request | Not supported initially | Filter, score, and select best free model | Return normalized error if no eligible model |
| Key available | Select eligible key using simple LRU | Quota-aware / health-aware selection | — |
| Key cooldown active | Exclude key | Provider-specific reset prediction | Continue to next eligible key/model |
| Upstream 429 | Mark key/model cooling; simple retry/failover | Retry-After and provider-specific reset behavior | Return normalized error when free capacity is exhausted |
| Upstream 5xx | Simple failover/retry | Provider-specific classification and health scoring | Return normalized error |
| Upstream ordinary 4xx | Do not blindly retry | Better local capability validation | Return normalized client/provider error |
| Payload exceeds target model context | Reject or use configured compatible alternative in later milestone | Capability-aware large-context routing and optional controlled truncation | Return context error if no compatible free model exists |
| Stream begins and then fails | Fail fast | Explore partial-stream recovery | Terminate stream |
| Router restart | Restore persisted state | More robust state recovery/consistency | — |
| All free capacity exhausted | Fail synchronously | More accurate reset prediction | No automatic paid fallback |

---

## 7. Testing Strategy

## MVP unit tests

Unit tests are required in MVP even though broader automated integration testing follows shortly afterward.

Cover at least:

- request normalization
- response normalization
- provider/model identity handling
- key selection
- LRU behavior
- cooldown behavior
- quota reservation
- quota reconciliation
- concurrency/locking behavior
- error normalization
- retry/failover policy
- context-limit validation
- configuration parsing

## Early post-MVP automated tests

Build a deterministic fake-provider harness that can simulate:

- successful responses
- 429 responses
- 4xx errors
- 5xx errors
- timeouts
- slow responses
- quota exhaustion
- stream interruptions
- different capability sets
- concurrent requests

This should become the primary way to test routing and failover logic without consuming real free-tier quota.

## Manual testing

Manual provider testing remains useful initially for validating:

- real request/response translation
- provider authentication
- streaming behavior
- OpenHands compatibility
- provider-specific quirks not captured by the fake-provider harness

---

## 8. Security & Privacy Roadmap

### 8.1 MVP

Assume a trusted, private deployment.

- Do not persist prompts by default.
- Do not persist completions by default.
- Do not log message contents at normal levels.
- Treat API keys as secrets.
- Avoid committing secrets to source control.
- Restrict network exposure appropriately for a private service.

### 8.2 Later

- encrypted API-key storage
- Admin API authentication
- client API keys
- RBAC
- audit logs
- secret rotation
- stronger separation between administrative and request-plane operations

---

## 9. Administrative API/UI Roadmap

Administrative management is explicitly postponed until after the routing architecture has stabilized.

The future Admin API should eventually manage:

- providers
- provider keys
- models
- model capabilities
- quota estimates
- cooldown policies
- routing weights
- fallback policies
- service status
- health information
- request statistics

The Web UI should consume the Admin API rather than bypassing it. This keeps administrative logic available to both humans and automation.

A particularly valuable future UI feature is an **explainable routing view** showing why a model was selected and why alternatives were excluded.

---

## 10. Explicit Non-Goals / Deferred Features

The following are intentionally outside the foreseeable MVP and early roadmap unless a concrete use case changes priorities:

- automatic paid-provider fallback
- public anonymous SaaS access
- billing/subscriptions
- multi-region deployment
- high-availability clustering
- Kubernetes as a requirement
- enterprise SSO
- mobile application
- queue-based deferred request execution
- broad support for every OpenAI endpoint
- image generation
- audio APIs
- embeddings unless a concrete application requires them
- fine-tuning infrastructure as part of the router itself

### Fine-tuning clarification

Fine-tuning refers to adapting/customizing a model with additional training data. It is not required for the core router, whose purpose is selecting and proxying existing free-tier models. It can remain a separate future project/use case unless the router eventually needs to expose a unified interface for custom models.

### Potentially valuable future features

These are not commitments, but are valid long-term ideas:

- streamlined/automatic provider onboarding
- richer capability discovery
- automated model metadata validation
- adaptive routing experiments
- model performance benchmarking
- routing simulation/replay against historical requests
- provider-specific quota/reset plugins
- richer analytics

---

## 11. Long-Term Architecture Direction

The intended evolution is:

```text
                  ┌──────────────────────────────┐
                  │ OpenAI-Compatible API        │
                  │ /v1/chat/completions        │
                  │ /v1/models                  │
                  └──────────────┬───────────────┘
                                 │
                                 v
                  ┌──────────────────────────────┐
                  │ Request Normalizer           │
                  └──────────────┬───────────────┘
                                 │
                                 v
                  ┌──────────────────────────────┐
                  │ Routing Engine               │
                  │                              │
                  │ MVP: exact model             │
                  │ Later: capability filtering  │
                  │ Later: quality scoring       │
                  │ Later: adaptive routing      │
                  └───────┬───────────┬──────────┘
                          │           │
                    Key/Quota     Model Registry
                    Manager
                          │           │
                          └─────┬─────┘
                                │
                    ┌───────────┼───────────┐
                    │           │           │
                    v           v           v
             Google Adapter  Mistral     Future Adapters
                              Adapter
                    │           │           │
                    └───────────┼───────────┘
                                │
                                v
                     Free Provider APIs
```

Supporting subsystems introduced over time:

```text
MVP
  Config → Local State → Logs

Later
  Config/Admin API → Persistent Store → Metrics → Web UI
```

The key architectural separation to preserve is:

```text
Request compatibility
        ≠
Provider translation
        ≠
Key selection
        ≠
Quota accounting
        ≠
Model selection
        ≠
Administrative management
```

Each concern should have a narrow interface so that the project's routing intelligence can become substantially more sophisticated without destabilizing the basic OpenAI-compatible proxy.

---

## 12. Current Project Definition

At the end of this requirements/grill-me session, the project can be summarized as follows:

> **Build a strictly $0, single-user, single-node LLM routing proxy that presents an OpenAI-compatible API, initially forwards exact-model requests through Google and Mistral using a small pooled set of API keys, persists enough local state to avoid immediately overshooting free-tier limits after restarts, and progressively evolves into a capability-aware, cost-efficient intelligent router that selects the cheapest adequate free model for each request.**

The first release should be deliberately boring: it needs to pass requests correctly, keep simple accounting, survive restarts, provide useful logs, and work with the user's real OpenHands workload. The sophistication belongs in later milestones, after each underlying layer has proven itself.
