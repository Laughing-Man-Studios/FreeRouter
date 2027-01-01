# M8 Milestone Report: Decision-Model Advisory Routing

**Date:** `2027-01-01`
**Milestone:** M8: Decision-Model Advisory Routing (milestone #9, epic #121)
**Feature ID:** `008-decision-model-advisory-routing`
**Current Batch:** Batch 4 (`#126`, tasks **T149–T152**)

## 1. Integration States (Separate Tracking per `AGENTS.md`)

1. **Work merged to `M8`:**
   - Batch 0 (`#122`, design, spec, plan, tasks, ADR-0016/ADR-0017): merged via PR #128.
   - Batch 1 (`#123`, config, credentials, client, isolated utility resource): merged via PR #134.
   - Batch 2 (`#124`, input minimization, hash/TTL cache, per-client disable, privacy guide): merged via PR #135.
   - Batch 3 (`#125`, bounded scoring, selection policy, shadow mode, explainability): merged via PR #136.
   - Batch 4 (`#126`, offline calibration replay, credential hygiene, docs, verification): implemented on branch `M8-Batch4-Verification` (awaiting review / **not yet merged** to `M8`).
2. **`M8` merged to `main`:**
   - **Not merged.** Baseline divergence before Batch 4 PR:
     `gh api repos/Laughing-Man-Studios/FreeRouter/compare/main...M8 --jq '{ahead_by, behind_by}'`
     returned `{"ahead_by": 12, "behind_by": 13}`.
   - An integration PR from `M8` into `main` is still required as part of milestone close-out.
3. **Milestone closure:**
   - **Open.** Issues `#126` and `#121` remain open pending Batch 4 review/merge, the `M8 -> main` integration PR, and final verification.

## 2. Shadow Evaluation & Promotion Decision (T149 / T150)

Measured local repository state on `2027-01-01`:

- `data/router.db` row counts (read-only inspection):
  - `telemetry_observations`: `0`
  - `request_logs`: `0`
  - `quota_windows`: `0`
- Shipped `config.yaml`: contains **no** `advisory` block.
- Exported shadow JSONL/log files in repo or `data/`: **none**.

| `spec.md` §12 Criterion | Status | Evidence / Gap |
| :--- | :--- | :--- |
| 1. Coverage (`>=100` multi-candidate decisions, `>=7` days, `>=20` agentic, `>=20` non-tool) | **Unmet** | `0` recorded multi-candidate shadow decisions |
| 2. Operational health & `$0` (`>=95%` valid signals, safe skips, `0` user failures, no quota breach, no non-free-tier) | **Unmet** | No live shadow run executed |
| 3. Outcome evidence (`>=20` disagreements with M5 sample floors, non-regression, improvement threshold) | **Unmet** | `0` telemetry observations / `0` disagreements |
| 4. Privacy & documentation review over recorded shadow logs | **Unmet** | Docs updated; no live shadow logs exist to audit |

**Explicit Promotion Decision (T150):**

- Keep `mode: shadow` as the default (active mode remains disabled).
- Keep `selection_policy: cheapest_adequate` as the default (no silent change).
- Retain default `max_weight_adjustment: 0.2` and `near_tie_margin: 0.02`.
- Keep shipped `config.yaml` without an `advisory` block.
- **No promotion or calibrated value is claimed.** `tests/test_advisory_calibration.py`
  uses synthetic fixtures to verify Scenario 16 / §12.1 offline replay tooling only.

## 3. Acceptance Scenario Traceability (Scenarios 1–16)

| # | Scenario | Test / Evidence Reference |
| :- | :--- | :--- |
| 1 | Disabled parity | `tests/test_shipped_config.py::test_shipped_config_exists_and_is_valid`, `tests/test_advisory_config.py::test_advisory_absent_needs_no_credential`, `tests/test_advisory_shadow_and_logging.py::test_skipped_pipeline_result_matches_sync_baseline_exactly` |
| 2 | Eligibility boundary | `tests/test_advisory_scoring.py`, `tests/test_advisory_shadow_and_logging.py` |
| 3 | Bounded scoring | `tests/test_advisory_scoring.py` (confidence zero, opposite biases, zero base weight, M5 multiplier clamp, zero magnitude parity) |
| 4 | Default policy | `tests/test_advisory_policy.py::test_default_cheapest_adequate_prefers_cheaper_for_simple_and_stronger_for_demanding`, `tests/test_advisory_policy.py::test_quality_first_restricts_reordering_to_near_tie_band` |
| 5 | Shadow mode | `tests/test_advisory_shadow_and_logging.py::test_shadow_mode_keeps_baseline_selection_and_logs_hypothetical` |
| 6 | Minimized input | `tests/test_advisory_minimization.py::test_extracts_latest_user_and_system_only_excluding_tool_and_earlier_turns`, `tests/test_advisory_minimization.py::test_extracts_text_parts_only_from_system_and_user_and_ignores_non_text_parts` |
| 7 | Size cap & missing text | `tests/test_advisory_minimization.py::test_size_cap_exact_boundary_and_separator_counts_toward_cap`, `tests/test_advisory_minimization.py::test_latest_user_empty_or_non_text_skips_without_falling_back_to_earlier_user` |
| 8 | Cache & tool loop | `tests/test_advisory_cache.py`, `tests/test_advisory_privacy.py::test_agentic_tool_loop_reuses_cached_classification_until_user_or_ttl_changes` |
| 9 | Per-client disable | `tests/test_advisory_client_policy.py` |
| 10 | Dedicated credentials & `$0` | `tests/test_advisory_config.py::test_dedicated_credential_isolation_and_no_leak`, `tests/test_advisory_resource.py::test_aliases_share_project_bucket_and_persist_isolated`, `tests/test_advisory_resource.py::test_breaker_and_tier_latch` |
| 11 | Failure isolation & quota fallback | `tests/test_advisory_client.py::test_status_and_timeout_error_mapping_no_retry`, `tests/test_advisory_resource.py::test_quota_fallback_triggers_once_on_quota_only`, `tests/test_advisory_shadow_and_logging.py::test_route_decision_provider_failure_degrades_to_baseline_without_retry` |
| 12 | Single candidate & explicit model | `tests/test_advisory_shadow_and_logging.py::test_single_candidate_and_explicit_model_do_not_call_advisory` |
| 13 | Explainable logs | `tests/test_advisory_shadow_and_logging.py::test_json_formatter_emits_advisory_allowlist_field`, `tests/test_advisory_privacy.py::test_sentinels_absent_from_outbound_request_cache_results_and_json_logs` |
| 14 | Shadow evaluation & promotion | `tests/test_advisory_calibration.py::test_empty_corpus_reports_unmet_criteria_and_stays_shadow`, this report, `docs/M8_ADVISORY_ROUTING_AND_PRIVACY.md` |
| 15 | Question-set versioning | `tests/test_advisory_config.py::test_question_set_v1_and_non_v1_validation`, `tests/test_advisory_cache.py::test_cache_key_sensitivity_to_excerpt_question_set_provider_and_model_chain`, `tests/test_advisory_scoring.py::test_non_v1_question_set_has_no_scoring_effect` |
| 16 | Weight calibration | `src/free_router/advisory/calibration.py`, `tests/test_advisory_calibration.py` (fixture verification only) |

## 4. Verification Results

- `uv run ruff check .`: passed (`All checks passed!`)
- `uv run ruff format --check .`: passed
- `uv run mypy --strict src/`: passed (`76 source files`)
- `npx --yes markdownlint-cli2`: passed (`0 issues in 50 files`)
- `make test-hermetic`: passed with no provider, key-ring, or `ROUTER_ADVISORY_*` credentials set (including BSD `sed -En` prefix scrubbing verified on macOS with sentinel env vars)
- `docker compose config -q`: passed with no `ROUTER_ADVISORY_*` set (`COMPOSE_DEFAULT_OK`) and verified optional pass-through with `ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY=ci-advisory` (`ROUTER_ADVISORY_GOOGLE_KEY_SECONDARY: null`)
- `make docker`: not run locally; PR #137 CI `Docker Build` job passed on GitHub Actions.

## 5. Carried Items & Explicit Non-Goals

- **Live shadow evaluation corpus:** Must be collected against real workloads (including OpenHands/agentic and non-tool chat) before any promotion to `mode: active` or calibration claim.
- **Google `v1beta` preview caveats (from `tasks.md` T136):** `CreateDecisionResponse` omits a top-level `model` field and omits a billing-tier indicator; per-model vs. shared per-project quota scope between `gemini-decision-2` and `gemini-decision-1` is not definitively confirmed (fallback stays disabled by default); launch latency figures remain unverified.
- **Exploratory rubric-style response scoring:** Explicitly out of scope for M8.
