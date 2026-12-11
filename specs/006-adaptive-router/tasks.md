# Task Breakdown: M5 Adaptive Router

**Feature ID:** `006-adaptive-router`
**Issues:** #24 (epic), #39 (planning/design), #25 (telemetry collector),
and #26 (reliability feedback loop), #107 (replay/defaults), #108 (verification)
**Companion documents:** `spec.md` (contract), `plan.md` (approach)
**ADRs:** 0012, 0013

Task numbering continues from M4, which ended at **T091**. M5 starts at **T092**.
Numbers are stable identifiers: a dropped task keeps its number and is marked
dropped rather than recycled.

Batch issues are created as sub-issues of #24 when each batch starts, per
`docs/SDD_WORKFLOW.md` § 27: #25 (Batch 1), #26 (Batch 2), #107 (Batch 3) and #108 (Batch 4).
This document is the plan those issues are cut from, so a batch that changes
shape records the change here rather than only in the issue.

## Ordering Rationale

```text
Batch 1  observe + persist          (no behaviour change)
              │
              ▼
Batch 2  estimates in scoring       (free ranking changes)
              │
              ▼
Batch 3  replay + defaults          (no behaviour change)
              │
              ▼
Batch 4  verification + report
```

- **Batch 1 comes first** because scoring has nothing to read until observations
  exist and persist. It also proves the privacy claim before any ranking depends on
  the data.
- **Batch 2 comes second** because it is the milestone's behavioural change. It is
  kept small: one lookup, one multiplier, one latency source switch, one log
  extension.
- **Batch 3 follows Batch 2** because replay is only meaningful against real
  observations. It can still run before Batch 2 ships by using Batch 1's data, but
  its report is about the multiplier defaults, so it is sequenced after them.
- **Batch 4 is verification, not implementation.** A failure there is a finding, not
  a quiet fix.

---

## Batch 0: Milestone Design (planning, no code)

**Maps to GitHub Issue:** `#39 Milestone Planning & Adaptive Telemetry Design`

- [x] **T092: Author the M5 design documents — this batch.**

  `specs/006-adaptive-router/spec.md`, `plan.md`, `tasks.md`, plus ADR-0012
  (observed telemetry and adaptive reliability) and ADR-0013 (offline replay for
  adaptive policy evaluation).

  **The design exercise the roadmap asked for is recorded with reasons, not
  assumptions** (spec § *Clarifications Recorded*):

  - *Rules, statistical scoring, bandits, or ML?* A time-decayed EWMA with a sample
    floor (S1). Transparent, one formula, recoverable, and testable without a
    training set.
  - *How does reliability enter the M4 score?* A bounded multiplier after the
    weighted score, not a weight and not a filter (S2).
  - *What counts as a failure?* Provider-attributable completion outcomes only;
    `429`, request-fault `4xx` and client aborts are excluded (S3).
  - *What can "dynamic quality" mean?* Structural validity only; the operator
    quality prior is untouched (S5).
  - *How is the estimator evaluated without spending quota?* Offline replay of
    metadata-only observations (S9).

  **The roadmap's separate research topic is answered as a boundary, not a
  promise.** M5 does not commit to a learning technique beyond the estimator it
  implements, and it does not infer semantic quality. The alternatives are recorded
  with why they were rejected.

  **The hard $0 constraint and explainability are preserved by construction.** No
  new path contacts a provider; replay reads a local file. Every `free` decision
  still emits one content-free record, now naming the multiplier and sample count.

**Verification & Stop:**

1. `markdownlint` clean.
2. Every open question in #39 has a recorded decision with its reasoning and the
   alternatives rejected.
3. Every acceptance criterion in #39 is traceable to a section of `spec.md` and a
   batch in this document.
4. `spec.md` stateable in one sentence: *the router learns how reliable and how fast
   each free model actually is, uses that evidence to adjust `free` selection, and
   can show the evidence in the log without ever storing a prompt.*
5. **STOP**, review, then merge the design batch and start Batch 1.

---

## Batch 1: Observe and Persist

**Maps to GitHub Issue:** `#25 Latency, Error Rate & Tool Call Telemetry Collector`

- [x] **T093: Add the `telemetry` configuration block and validation.**

  `core/config.py`: `TelemetryConfig` with `half_life_seconds`, `min_samples`,
  `reliability_floor`, `retention_days`, `max_observations`; `Config.telemetry`
  optional. Presence enables collection; absence means exact M4 behaviour (S8).

  Validation names the offending key: non-positive half-life, `min_samples < 1`,
  floor outside `[0, 1]`, non-positive retention or row cap, unknown key. Add the
  block to the shipped `config.yaml` with the documented defaults.

  **A test asserts that no `telemetry` block leaves M4 scores unchanged**, so the
  switch is proven rather than asserted.

- [x] **T094: Create the telemetry tables and migration.**

  `db/schema.py`: `telemetry_aggregates` and `telemetry_observations` as specified
  in `plan.md` § *Data / Persistence Changes*. Migration `0004_telemetry.py` creates
  both tables and their indexes; the downgrade drops only them.

  **No column can hold payload.** The observation table stores outcome, status,
  latency, validity flags, token counts and the decision snapshot; the decision
  snapshot stores model ids, components and weights. A schema test enumerates the
  columns and asserts that none is a text body for prompt, completion, tools or
  images.

- [x] **T095: Implement the EWMA and the estimate state.**

  `core/telemetry.py`: `Outcome`, `ObservedEstimate`, `EstimateState`, `decay()`.
  Four metrics per model — latency, completion success, tool-call validity, quota
  prediction error — each with its own value and sample count. Missing data is
  `None`, not zero. Only `success`, `invalid_response` and `timeout` update the
  scored latency metric; every outcome records its latency for diagnostics.

  The floor is per metric. `decay()` clamps negative elapsed time to zero and seeds
  the first observation directly. Unit tests cover half-life, long gaps, first
  value, and the floor boundary.

- [x] **T096: Implement the recorder, the queue and the writer.**

  `core/telemetry.py`: `TelemetryRecorder.observe()` updates in-memory state
  synchronously and enqueues; `estimates_for()` returns a frozen value;
  `start()`/`close()` manage one background writer. The queue is bounded and never
  blocks the request path; a full queue drops the newest observation and counts it.

  `telemetry/persistence.py`: one transaction per observation inserts the row and
  upserts the aggregate. A failed write logs once per transition and leaves the
  in-memory estimate authoritative. A test injects a failing writer and asserts the
  caller is unaffected.

- [x] **T097: Restore estimates at startup and enforce retention.**

  Load `telemetry_aggregates` before traffic is served; skip a corrupt row with a
  warning that names provider/model. Do not replay observations into estimates.

  Retention runs at startup and periodically: delete observations older than
  `retention_days`, then the oldest rows beyond `max_observations`. Aggregates are
  never pruned. Tests cover age, count, and the no-op case.

- [x] **T098: Classify outcomes and structural validity.**

  `classify_failure(exc) -> Outcome` maps the existing exception types to
  `provider_error`, `rate_limited`, `timeout`, `transport_error`,
  `request_error` and `client_aborted`, using the table in `spec.md` § 2.
  `structural_validity(request, response)` checks tool-call names and JSON
  arguments, JSON content for `json_object`/`json_schema`, empty completions, and
  the streaming terminal event.

  The streaming renderer accumulates tool-call argument fragments so a reassembled
  call is judged, not a partial one. Tests cover each outcome and each validity
  case, including the Gemini whole-call-in-one-delta shape.

- [x] **T099: Wire observation into both dispatch paths.**

  `core/dispatch.py`: optional recorder; start a monotonic timer at entry and record
  one terminal observation in a `finally`. Internal retries and key failovers are
  one request, not several observations.

  `api/stream_dispatch.py` and `api/routes.py`: record a pre-delivery failure from
  the exception; record the terminal stream outcome after the iterator finishes or
  raises; classify a client disconnect as `client_aborted`. Ensure exactly one
  observation per request on each path.

  **Verification:** a unary request and a streaming request against the same
  synthetic provider produce the same outcome category; a retried-then-successful
  request produces one `success`, not a failure plus a success.

**Batch 1 stop condition:** telemetry enabled, requests served unchanged, and the
database contains the expected rows with no payload. `make check` green.

---

## Batch 2: Estimates in Scoring

**Maps to GitHub Issue:** `#26 Dynamic Reliability & Quota Prediction Update Feedback Loop`

- [x] **T100: Read estimates in `score_model`.**

  `core/routing.py`: `score_model(model, policy, estimates=None)`. `None` produces
  the M4 score exactly. `ModelScore` gains `base`, `multiplier` and `observed`;
  `total` becomes the final score. `resolve_request`/`select_model` take an optional
  `estimate_lookup` callable so routing does not import persistence.

  **A parity test asserts `estimates=None` is byte-for-byte the M4 score** for the
  existing M4 fixture set.

- [x] **T101: Apply the reliability multiplier and the latency source switch.**

  Compute `multiplier = floor + (1 - floor) * success_rate` when the outcome floor
  is met, else `1.0`. Use observed total latency when the latency floor is met, else
  the operator prior. Clamp the final score to `[0, 1]`; never exclude on estimate.

  Tests: zero success rate yields `floor`, not exclusion; recovery raises the
  multiplier; observed latency above the ceiling scores `0` and stays eligible.

- [x] **T102: Extend the decision record and the log allowlist.**

  `RoutingDecision` gains `estimates` (enabled, half-life, min samples, floor) and
  per-candidate `observed` (reliability, multiplier, latency, latency source,
  samples). `core/logging.py` allowlists exactly the new field names.

  The record must satisfy `score == sum(contributions) * multiplier` and contain no
  content. A test parses the JSON log line and asserts both.

- [x] **T103: Wire the recorder into the route and prove explicit parity.**

  `api/routes.py` constructs the recorder during startup, passes the estimate lookup
  to `resolve_request`, and keeps the recorder on `app.state` for shutdown. Explicit
  requests still bypass scoring and emit no `routing_decision`.

  **Verification:** the full existing explicit-model suite passes with telemetry
  enabled and non-neutral estimates present.

**Batch 2 stop condition:** `free` selection responds to observed reliability and
latency; explicit selection does not; every decision is explainable. `make check`
green.

---

## Batch 3: Replay and Defaults

- [x] **T104: Implement the pure replay function.**

  `telemetry/replay.py`: `replay(observations, settings) -> ReplayReport`. Sort by
  timestamp, run the same EWMA state machine as the recorder, and for each `free`
  decision snapshot recompute base scores under the supplied weights, apply the
  multiplier, and re-rank.

  The report includes final estimates, multiplier ranges, selections that changed,
  longest demotion, recovery time, quota-error and tool-validity summaries, the
  settings used, and the stated limitation. Tests use a hand-built sequence and
  assert the estimates match the recorder exactly.

- [x] **T105: Add the `python -m` entry point.**

  `python -m free_router.telemetry.replay --db data/router.db --half-life 3600
  --min-samples 5 --floor 0.5 [--weights quality=0.6,tool_support=0.3,latency=0.1]`
  prints JSON. Opens SQLite read-only, writes nothing, makes no HTTP call. A missing
  or empty database exits non-zero with the path named; malformed rows are skipped
  and counted.

  **A test installs an HTTP transport that fails on use**, proving the harness
  cannot spend quota.

- [x] **T106: Evaluate the shipped defaults and record the result.**

  Run replay over the observations collected in Batch 1/2's live use and over the
  deterministic fake-provider sequence. Compare the shipped defaults against at
  least two alternatives for half-life, floor and weights. Record the numbers and
  the chosen defaults in this document and in the milestone report.

  If a default changes, it changes in `config.yaml` and the reason is recorded. The
  formula does not change to fit the data.

  **Result (2026-12-08).** Replay ranks each snapshot under the weights it recorded
  (`weights_source: "stored"`); no weight override was passed for these runs.

  1. **Live corpus reproducibility check (`data/router.db`, captured 2026-12-07, local-only / gitignored):**
     - `uv run python -m free_router.telemetry.replay --db data/router.db`
       replayed 6 observations (`5` `free` decision snapshots, `1` explicit-model row
       with JSON `'null'` in `decision`, `0` malformed rows) over a 42.5s window
       (`18:49:48Z`–`18:50:30Z`).
     - Reproduced `telemetry_aggregates` identically: `google/gemini-3.5-flash-lite`
       `latency_ms=5393.479296629943`, `ttfb_ms=670.7279580004979`,
       `success_rate=1.0`, `tool_success_rate=1.0`,
       `quota_error_ratio=0.498056237949424` (`6/6/1/6` samples).
     - Caveat: `config.yaml` declares 1 model and all 6 live outcomes were `success`,
       so this corpus validates aggregate reproducibility only and cannot measure
       selection changes, demotion, recovery, or half-life sensitivity.
  2. **Deterministic multi-model evaluation (`tests/test_telemetry_replay.py::_deterministic_multi_model_sequence`):**

     | Policy | Changed Selections | Longest Demotion (s) | Rank Recovery (s) | EWMA Recovery (s) | Final Multiplier |
     | :--- | ---: | ---: | ---: | ---: | ---: |
     | Shipped (`hl=3600, min=5, floor=0.5, 0.6/0.3/0.1`) | 5 | 7200.0 | 6300.0 | 9900.0 | 0.9948 |
     | `half_life=900` | 7 | 7800.0 | 4500.0 | 4500.0 | 1.0000 |
     | `half_life=14400` | 0 | — | — | 13500.0 | 0.9658 |
     | `floor=0.25` | 7 | 9900.0 | 8100.0 | 9900.0 | 0.9922 |
     | `floor=0.75` | 0 | — | — | 9900.0 | 0.9974 |
     | `min_samples=2` | 5 | 7200.0 | 6300.0 | 9900.0 | 0.9948 |
     | `min_samples=10` | 3 | 5400.0 | 6300.0 | 9900.0 | 0.9948 |
     | `weights=0.8/0.1/0.1` | 3 | 4500.0 | 4500.0 | 9900.0 | 0.9948 |
     | `weights=0.4/0.3/0.3` | 4 | 5400.0 | 4500.0 | 9900.0 | 0.9948 |

     `—` means the report emitted `null`: no demotion was observed, so there was no
     rank recovery to measure. "Rank Recovery" is the canonical measure (time from
     the end of the last failure burst to regaining neutral first place). "EWMA
     Recovery" is supplementary: the time for the success-rate EWMA to reach the
     report's `recovery_success_threshold` (0.90), which can occur without the model
     ever losing first place.

     **Decision:** Keep the shipped `config.yaml` defaults (`half_life_seconds: 3600`,
     `min_samples: 5`, `reliability_floor: 0.5`, `weights: 0.60/0.30/0.10`).

     **What this comparison does and does not show.** The sequence is hand-built and
     its burst spacing was chosen so a 3600s half-life demotes within the window, so
     the table is a sensitivity demonstration, not a measurement that 3600/0.5 is
     optimal: the three settings move selections, demotion length and recovery in the
     expected directions, and none of the alternatives is cleaner. The live corpus
     cannot settle the question either (one model, 42.5s, all successes). The numbers
     above are the evidence the milestone report may cite; they should be carried
     into Batch 4 rather than presented as a tuning result from production traffic.

**Batch 3 stop condition:** replay reproduces the live estimates, the defaults are
justified with numbers, and no provider call is possible from the harness. `make
check` green.

---

## Batch 4: Verification and Milestone Report

- [x] **T107: Build the exit-criteria matrix and run the deterministic paths.**

  Every `spec.md` acceptance scenario (Scenarios 1–15) has a named test in
  `tests/test_m5_verification.py`, alongside deterministic fake-provider tests for
  `timeout`, streamed invalid tool-call reassembly, invalid JSON (`json_object`),
  empty completion, and `client_aborted`.

  **Deterministic Verification Matrix (`uv run pytest -v tests/test_m5_verification.py`, 21/21 passed, observed 2026-12-11):**

  | Scenario / Path | Test | Observed Result | Label |
  | :--- | :--- | :--- | :--- |
  | Scenario 1 (success updates estimate, no content) | `test_scenario_1_successful_completion_updates_estimate` | `outcome="success"`, `outcome_samples=1`, `latency_samples=1`, sentinel strings absent from SQLite | **observed** |
  | Scenario 2 (below floor unchanged) | `test_scenario_2_below_sample_floor_ranking_unchanged` | `multiplier=1.0`, `latency_source="prior"`, M4 winner `gemini-3.5-pro` retained | **observed** |
  | Scenario 3 (sustained failures demote) | `test_scenario_3_sustained_failures_demote_model` | `gemini-3.5-pro` `multiplier=0.5`, `gemini-3.5-flash-lite` selected | **observed** |
  | Scenario 4 (`429` is capacity, not unreliability) | `test_scenario_4_rate_limit_429_does_not_lower_reliability` | `outcome="rate_limited"`, cooldown entered, `outcome_samples=2`, `success_rate=1.0` unchanged | **observed** |
  | Scenario 5 (`5xx` lowers reliability, never excludes) | `test_scenario_5_provider_5xx_lowers_reliability_without_exclusion` | `outcome="provider_error"`, sole model retains `multiplier=0.5` and serves `200` | **observed** |
  | Scenario 6 (recovery follows successes) | `test_scenario_6_recovery_follows_sustained_successes` | `success_rate > 0.95` after sustained successes, `gemini-3.5-pro` regains `#1` without reset | **observed** |
  | Scenario 7 (observed latency replaces prior) | `test_scenario_7_observed_latency_replaces_prior_after_floor` | Requests 1–3 `latency_source="prior"`; request 4 `latency_source="observed"` (`latency_samples=3`) | **observed** |
  | Scenario 8 (invalid tool call) | `test_scenario_8_invalid_tool_call_is_structural_failure` | `outcome="invalid_response"`, `tool_valid=0`, `success_rate=0.0`, `tool_success_rate=0.0` | **observed** |
  | T107 (streamed invalid tool-call reassembly) | `test_deterministic_streamed_invalid_tool_call_reassembly` | Fragmented SSE tool call with invalid JSON -> `outcome="invalid_response"`, `tool_valid=0` | **observed** |
  | T107 (invalid JSON structured output) | `test_deterministic_invalid_json_structured_output_is_invalid_response` | Non-JSON `json_object` -> `outcome="invalid_response"`, `structured_valid=0` | **observed** |
  | T107 (empty completion) | `test_deterministic_empty_completion_is_invalid_response` | HTTP `200` whitespace-only -> `outcome="invalid_response"` | **observed** |
  | T107 (timeout) | `test_deterministic_timeout_records_failure_and_scored_latency` | `504`, `outcome="timeout"`, `outcome_samples=1`, `latency_samples=1`, `success_rate=0.0` | **observed** |
  | T107 (client abort) | `test_deterministic_client_abort_records_client_aborted_without_reliability_penalty` | `outcome="client_aborted"`, `outcome_samples=0`, `success_rate=None` | **observed** |
  | Scenario 9 (explicit ignores estimates) | `test_scenario_9_explicit_model_ignores_estimates_and_still_observes` | Explicit `pro` dispatches `200`, `0` `routing_decision` logs, observation recorded | **observed** |
  | Scenario 10 (persistence failure non-fatal) | `test_scenario_10_persistence_failure_does_not_fail_request` | `200` returned, in-memory `outcome_samples=2`, 1 `telemetry_write_failed` warning | **observed** |
  | Scenario 11 (restart restore) | `test_scenario_11_estimates_survive_restart_and_rank_first_request` | Second app instance restores `samples=3, multiplier=0.5` and demotes `pro` on first request | **observed** |
  | Scenario 12 (retention bounds history) | `test_scenario_12_retention_bounds_history_and_preserves_aggregates` | 6 rows (2 expired + 4 recent) pruned to 3; `telemetry_aggregates` preserved | **observed** |
  | Scenario 13 (replay read-only, zero HTTP) | `test_scenario_13_replay_reads_readonly_and_spends_no_quota` | DB bytes unchanged, zero outbound HTTP, `changed_selection_count >= 1` | **observed** |
  | Scenario 14 (explainable, content-free) | `test_scenario_14_routing_decision_is_explainable_and_content_free` | `score == sum(contributions) * multiplier`, sentinel strings absent | **observed** |
  | Scenario 15 (telemetry absent is M4) | `test_scenario_15_telemetry_absent_matches_m4_behaviour` | `0` telemetry rows, `estimates.enabled=False`, `multiplier=1.0` | **observed** |
  | Spec §10 (unknown telemetry config key) | `test_telemetry_unknown_config_key_rejected` | Startup raises `ConfigError` naming `reliability_flor` | **observed** |

- [x] **T108: Run the live verification.**

  **Run 2026-12-11 13:27–13:28 UTC.** Two local `uvicorn` instances ran against
  temporary SQLite databases in `/tmp/m5-live-verify/`:

  | Check | Condition | Observed Result | Label |
  | :--- | :--- | :--- | :--- |
  | Shipped `config.yaml` unary + tools + stream (`:8131`) | `model="free"`, `min_samples=5` | Unary `200`, tools `200` (`tool_valid=1`), stream `200` (5 SSE lines, `ttfb_ms=684.3`, `latency_ms=687.88`); sentinel prompt absent from SQLite | **observed** |
  | Restart restore (`:8131` restarted on `shipped.db`) | Post-restart `model="free"` | `telemetry_aggregates_restored: 1`; post-restart `200` (`google/gemini-3.5-flash-lite`); aggregate updated to `4` samples (`success_rate=1.0`, `tool_success_rate=1.0`, `quota_error_ratio=0.1764`) | **observed** |
  | Two-model temp config (`:8132`, Google + Mistral) | `model="free"` unary + stream | Both `200` (stream 6 SSE lines, `ttfb_ms=576.83`, `latency_ms=911.01`); `routing_decision` logged both candidates (`0.826` vs `0.790`) with `observed` blocks | **observed** |
  | Offline replay on live DB (`two_model.db`) | `python -m free_router.telemetry.replay` | `observation_count=2`, `free_decision_count=2`, `skipped_malformed_rows=0`, `quota_error_summary` (`mean_error_ratio=0.3382`, `22` reserved / `45` actual), `limitation` present | **observed** |
  | Real provider `429` in live run | Normal free-tier traffic (no fault injection) | No natural `429` occurred during the 6 live requests; `429` exclusion verified deterministically in T107 (`test_scenario_4`) | **not observed** (carried) |

- [x] **T109: Write the milestone report and update the exit criteria.**

  **Milestone Report (M5 — Adaptive Router):**
  - **Small-sample limitation:** At this project's traffic volume (a few dozen requests per day), M5's estimates are useful for **gross reliability and latency differences** (such as repeated timeouts or `5xx` failures versus healthy completions), **not** fine-grained quality ranking.
  - **Explicit Non-Goals check (`spec.md`):** Reviewed against the implementation—no semantic quality inference, no LLM-as-judge, no contextual bandits/ML, no per-key reliability, no quota-ratio scoring, no reservation estimator changes, no live shadow traffic, and no prompt/completion content in SQLite or logs.
  - **Integration & close-out states (kept separate):**
    1. *Work merged to `M5`:* Batches 0–4 (`#106`, `#109`, `#110`, `#111`, `#112`) are merged to `M5` (`48fcec0`).
    2. *`M5` merged to `main`:* Integration PR `#113` merged (`71a205c`); `compare/main...M5` reports `ahead_by: 0`.
    3. *Milestone closed:* Milestone `#6`, epic `#24` and batch issue `#108` are closed.

- [x] **T110: Close out and carry forward.**

  Completed 2026-12-11: `M5-Batch4-Verification -> M5` merged as `48fcec0`, `M5 -> main` integration merged as `71a205c`, `compare/main...M5` reported `ahead_by: 0`, and `#108`, `#24` and Milestone `#6` were closed. Carried items are recorded above.

**Batch 4 stop condition:** every exit criterion is met with evidence or recorded as
unmet, `make check` and `make test-hermetic` are green, and the milestone report is
in this file.

---

## Exit Criteria

| Criterion | Source | Status |
| :--- | :--- | :--- |
| Provider/model latency is recorded, with TTFB and total | ROADMAP M5 | **Met** — observed live (`latency_ms=687.88`, `ttfb_ms=684.3`) and in T107 Scenario 1 & 7 |
| Observed success/failure rates are recorded and update estimates | ROADMAP M5 | **Met** — observed in T107 Scenarios 1, 3, 4, 5, 6 and live SQLite aggregates |
| Tool-call success/failure is recorded where tools are used | ROADMAP M5 | **Met** — observed live (`tool_valid=1`) and in T107 Scenario 8 (unary & streamed) |
| Quota prediction accuracy is recorded | ROADMAP M5 | **Met** — observed live (`quota_error_ratio=0.1764` / `0.3382` mean) and in replay report |
| Reliability/availability estimates update over time and recover | ROADMAP M5 | **Met** — observed in T107 Scenario 6 (EWMA recovery without manual reset) |
| Dynamic quality is explored and its boundary documented | ROADMAP M5 | **Met** — `spec.md` § 6, ADR-0012; structural validity only, operator prior untouched |
| Adaptive routing policies are evaluated without spending quota | ROADMAP M5 | **Met** — T104–T106, T107 Scenario 13 (zero-HTTP guard), T108 live DB replay |
| Hard $0 constraint is preserved | CONSTITUTION §2.1 | **Met** — no paid endpoints, replay offline/read-only, `make test-hermetic` green |
| Major routing decisions remain explainable | CONSTITUTION §9, ROADMAP §3.16 | **Met** — `routing_decision` carries `estimates`, `observed`, `multiplier`, `samples`, no content |
| Explicit-model behaviour is unchanged | CONSTITUTION §7.2 | **Met** — T103 & T107 Scenario 9 (`0` `routing_decision` logs, poor estimates ignored) |

## Carried Items

- **Per-key reliability:** Deferred (`spec.md` S10); unit remains `(provider, model_id)`.
- **Semantic quality estimation / feedback signals:** Deferred (`spec.md` S5); M5 observes structural validity only.
- **Estimator correction from `quota_error_ratio`:** Deferred (`spec.md` S6); recorded and reported, not acted on.
- **Multi-hop fallback chains:** Deferred (`spec.md` *Explicit Non-Goals*).
- **OpenAI-valid text-only content arrays:** Carried from M4 (`005-quality-first-free-router/tasks.md`).
- **Live `429` (`rate_limited`) observation:** Not observed organically during T108's 6 normal live requests (no fault injection); verified deterministically in T107 (`test_scenario_4_rate_limit_429_does_not_lower_reliability`).
