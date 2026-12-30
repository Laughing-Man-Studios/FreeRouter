# Provider Adapter & Onboarding Guide

This guide describes how to onboard a new free-tier LLM provider into FreeRouter using either a declarative `ProviderTemplate` (for OpenAI-compatible APIs, typically under 30 minutes) or a custom Python `ProviderAdapter` subclass (for non-OpenAI wire formats).

## 1. Onboarding an OpenAI-Compatible Provider (<30 minutes)

1. **Complete the 8-item TOS/eligibility checklist** under `docs/providers/<name>.md` (`ROADMAP.md` §2 Principle 8, `CONSTITUTION.md` §6.1).
2. **Create a catalog template** in `src/free_router/providers/template_definitions/<name>.yaml` (or in `ROUTER_TEMPLATES_DIR`):
   - Set `protocol: openai_compatible`, `base_url` (`https://` required), `chat_path`, and optional `models_path`.
   - Use honest provenance: `assumed` (no `source`) for unverified `Capabilities`, and `placeholder` for unverified `QuotaDimension` limits.
   - Never include API keys, `env_var` overrides (ADR-0002 `<PROVIDER>_KEY_<ALIAS>` governs), or `key_cap` overrides (`_KEY_CAPS` in `src/free_router/core/config.py` governs, defaulting unlisted providers to `2`).
   - `extra_headers` is restricted to the non-secret allowlist (`HTTP-Referer`, `X-Title`, `User-Agent`).
   - `compliance.pooling_policy` defaults to `unknown`. For `unknown` or `prohibited`, `ProviderPacer` enforces a code-owned minimum interval of `1000 ms` (`CONSERVATIVE_MIN_REQUEST_INTERVAL_MS`) that templates cannot lower.
3. **Register the provider (disabled snapshot copy):**

   ```bash
   curl -X POST http://127.0.0.1:8000/admin/v1/providers \
     -H "Authorization: Bearer $ROUTER_ADMIN_TOKEN" \
     -H "If-Match: 0" \
     -H "Content-Type: application/json" \
     -d '{"template": "<name>"}'
   ```

   Registration creates **no** keys and **no** models, stores an immutable snapshot copy in `managed_configs` (`resource_type = "provider_template"`), and sets `enabled: false`. Later edits to the YAML file do not alter the registered snapshot until you disable the provider and re-register.
4. **Add credentials** via `POST /admin/v1/providers/<name>/keys` (encrypted at rest) or environment variable `<PROVIDER>_KEY_PRIMARY`.
5. **Add confirmed model overrides** via `PUT /admin/v1/models/<provider>/<model>`.
6. **Run the health check runner** before enabling:

   ```bash
   curl -X POST http://127.0.0.1:8000/admin/v1/providers/<name>/health-check \
     -H "Authorization: Bearer $ROUTER_ADMIN_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"model_id": "<name>/<model>", "check_models_list": true, "check_completion": true, "check_streaming": true, "check_tools": true}'
   ```

7. **Enable the provider** via `PUT /admin/v1/providers/<name>` with `{"enabled": true}` and `If-Match: <revision>`.

## 2. Health Check Enablement Gate

- Any currently-disabled or newly registered provider requires a **process-local** passing (`gating_eligible: true`) health check before `PUT /admin/v1/providers/{provider} {"enabled": true}` succeeds; otherwise the API returns `409 health_check_required` and records a rejected `provider.update` audit event.
- Health checks never auto-enable a provider, never run at startup or `/health`, and never leak secrets or raw provider error bodies.
- `bypass_cooldown: true` is the only bypass flag; it allows probing during an active cooldown without bypassing credentials, `_KEY_CAPS`, template validation, strict `$0` targets, or `ProviderPacer`.
- A pass is invalidated by process restart, template re-registration, or any create/rotate/status/delete mutation of that provider's keys. It survives disable → enable within the same process.
- Already-enabled M6/config providers stay enabled without a retroactive check.

## 3. Config-Driven Wall-Clock Quota Resets

Daily fixed windows (`reset: fixed` and `window_seconds: 86400`) accept optional wall-clock reset fields backed by stdlib `zoneinfo` and bundled `tzdata`:

```yaml
quota:
  - resource: requests
    limit: 500
    window_seconds: 86400
    reset: fixed
    reset_timezone: America/Los_Angeles
    reset_time_of_day: "00:00"
    provenance: measured
```

- `reset_time_of_day` defaults to `"00:00"` when `reset_timezone` is set.
- Spring-forward days span 23 hours and fall-back days span 25 hours; `prune()` retains all entries inside the live local bucket.
- Legacy `fixed` windows without timezone fields keep monotonic-epoch behavior.

## 4. Authoring a Custom Adapter (`protocol: custom`)

For providers whose wire format is not OpenAI chat-completions compatible:

1. Create `src/free_router/providers/<name>/adapter.py` implementing the `ProviderAdapter` protocol (`supports_streaming`, `chat_completion`, `stream_chat_completion`) in `src/free_router/providers/base.py`.
2. Add the provider name to `BUILTIN_CUSTOM_PROVIDERS` in `src/free_router/providers/templates.py` and dispatch to it in `build_adapter()` in `src/free_router/providers/base.py`.
3. Optionally add a non-registrable `protocol: custom` reference YAML file in `src/free_router/providers/template_definitions/`.
4. Document the compliance evaluation and update `_KEY_CAPS` in `src/free_router/core/config.py` if TOS explicitly permits pooling.

## 5. Target Guided Onboarding Workflow

In M7, the automated/assisted steps are template selection, disabled snapshot registration, optional `GET /models` connectivity check, and the staged health check runner. Operator confirmation is always required for credentials, capability provenance, free-tier quota limits, TOS review, and final enablement.

## 6. Repository Workflow & Verification

Follow `AGENTS.md` for branch targeting (`M7` integration branch for batch PRs, never `main`), PR metadata verification (`gh pr view`), project board status updates, and running `make check`, `make test-hermetic`, and `make docker`.
