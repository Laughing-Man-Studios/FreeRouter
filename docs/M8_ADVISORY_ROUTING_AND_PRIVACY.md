# M8 advisory routing and privacy controls

This document describes the privacy, input-minimization, caching, per-client
disable, and strict `$0` controls for the optional M8 decision-model advisory
routing stage.

The normative behavior is in `specs/008-decision-model-advisory-routing/spec.md`
(§§ 3, 5–6) and `docs/adr/0017-isolated-advisory-utility-resource-and-privacy.md`.

## Opt-in and off-by-default behavior

The advisory stage is **disabled by default**:

- Enabling it requires explicitly adding an `advisory` block to `config.yaml`.
  There is no separate boolean enable flag; the shipped `config.yaml` omits the
  block entirely.
- When `advisory` is absent, no decision-model client, cache, credential lookup,
  or outbound call is constructed, and routing is unchanged from the baseline
  M4/M5/M6 pipeline.
- When `advisory` is configured, `mode` defaults to `shadow`. Switching to
  `active` is an explicit operator action after promotion criteria are met.

## Third-party excerpt exposure and free-tier data-use caveat

Enabling the advisory stage sends a minimized, potentially sensitive excerpt of
the latest user turn (and bounded system-prompt excerpt) to the configured
third-party decision provider **even if the chat completion request is later
routed to a different provider**.

For the initial `google` provider (verified `2026-12-31` against Google's
official Gemini API documentation in `specs/008-decision-model-advisory-routing/tasks.md`
**T136**):

- **Data-use terms:** Free-tier content may be used by Google to improve its
  products (<https://ai.google.dev/gemini-api/docs/terms>).
- **Verified free-tier limits:** `200 RPM`, `50,000 TPM`, `10,000 RPD`
  (<https://ai.google.dev/gemini-api/docs/rate-limits>), enforced **per project**
  (not per API key).
- **Fallback quota scope:** Whether `gemini-decision-2` and `gemini-decision-1`
  share one per-project bucket is **not definitively confirmed** in Google's
  documentation. Fallback therefore stays disabled by default (fail-closed)
  unless explicitly enabled with verified shared-dimension accounting.
- **No non-free-tier response indicator:** `CreateDecisionResponse` omits a
  billing-tier field (<https://ai.google.dev/api/decisions>). Using a dedicated
  Google project with **no billing account attached** is the primary `$0`
  guarantee; the runtime non-free-tier latch is defense in depth.
- **Preview contract caveats:** The endpoint is served on `v1beta` and omits a
  top-level `model` field in `CreateDecisionResponse` (the client records
  `request.model` when absent and validates it strictly if present). Latency
  claims from launch coverage remain unverified and are not hardcoded.

## Input minimization, exclusions, and size caps

Before any decision-model call, the router extracts a deterministic, minimal
excerpt using `select_excerpt_source` and `build_excerpt`:

- **Included:**
  - The **most recent** `role = "user"` message only (string content or
    `{"type": "text", "text": "..."}` parts). Text segments are filtered to
    non-empty-after-strip segments, joined with `\n`, and stripped. If the
    latest user message is empty, whitespace-only, or contains only non-text
    parts, the stage does **not** fall back to an earlier user turn; it skips
    with `no_user_text`.
  - A bounded excerpt of concatenated `role = "system"` text (string content or
    text parts). Empty-after-strip segments are filtered, remaining segments are
    joined with `\n`, sliced to `[:max_system_chars]`, and trimmed. Setting
    `max_system_chars: 0` omits system text entirely.
- **Structurally excluded:** Earlier conversation turns, `role = "assistant"`
  messages and `tool_calls`, `role = "tool"` messages and tool outputs, tool
  declarations (`tools`), `tool_choice`, `response_format`, images, files,
  attachments, audio, and unknown content part types. Excluded fields are never
  passed into `build_excerpt`.
- **Transmitted format and ordering:** When no system excerpt is present, the
  model receives `user_text`. Otherwise, it receives the system excerpt before
  the user text: `f"{system_excerpt}\n\n{user_text}"`.
- **Size cap (`max_input_chars`):** User text is **never** silently truncated.
  If the combined excerpt length (`len(combined_text)`) exceeds
  `max_input_chars`, the stage skips with `input_too_large` and makes no call.
  The `\n\n` separator counts toward `max_input_chars` when a system excerpt is
  present. Equality (`len(combined_text) == max_input_chars`) passes.

## Signal caching and tool-loop reuse

Signals are cached in a process-local, in-memory, bounded FIFO cache
(`AdvisorySignalCache`):

- **Hash-only keys:** Keys are SHA-256 hex digests over the exact combined
  excerpt string, `question_set.version`, question definitions (ids, prompts,
  options), provider, and ordered model chain.
- **No raw excerpt stored:** Values contain only validated probabilities,
  confidence, `model_version`, `model_used`, `quota_fallback_used`,
  `fallback_trigger`, and timestamps.
- **Monotonic TTL:** Expiry is checked solely against `time.monotonic()`, so
  wall-clock jumps cannot extend an entry's TTL. Cache hits do **not** move an
  entry or refresh its timestamp.
- **Bounded FIFO eviction:** On insertion (`put`), expired entries are purged
  first; if the cache is still at `cache_max_entries`, the oldest inserted entry
  is evicted (`popitem(last=False)`).
- **Agentic tool-loop reuse:** Because extraction considers only the latest user
  turn and bounded system excerpt, tool-loop turns that append assistant/tool
  messages without a new user turn produce the same excerpt and reuse the cached
  classification without a second outbound call while TTL holds.
- **Lifecycle:** The cache is process-local, never persisted to SQLite, and
  unaffected by administrative snapshot publications.

## Per-client disable and trusted-plane limitation

The router reads `X-Router-Client-Id` and matches it **exact and
case-sensitively** against `advisory.disabled_clients`:

- Valid client identifiers must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$` using
  `re.fullmatch` with no stripping. Leading/trailing spaces, trailing newlines,
  slashes, quotes, control characters, non-ASCII characters, empty values, or
  values over 128 characters are invalid.
- Both `advisory.disabled_clients` configuration validation and header parsing
  share this exact rule so malformed entries fail startup closed.
- Absent, empty, or malformed headers map to `unidentified`, which can itself be
  listed in `disabled_clients`. Raw malformed header values are never returned
  or logged.
- The check runs **before** input extraction, cache lookup, quota/breaker
  interaction, or any outbound call in **both** `shadow` and `active` modes. A
  disabled client skips with `client_disabled`.

> **Trusted-plane limitation:** The request plane has no client authentication
> in M8. `X-Router-Client-Id` is an operator-supplied policy label, **not**
> authentication or an adversarial isolation boundary. Any caller able to set
> HTTP headers can spoof it.

## Observability, secrets, and $0 controls

- **Content-free logging:** Structured JSON logs use `JsonFormatter`'s explicit
  allowlist (`_ALLOWED_EXTRA_FIELDS`). Prompt text, excerpts, completions, tool
  arguments/results, credentials, raw client headers, and provider error bodies
  are excluded from logs and persistence.
- **Dedicated credentials:** Advisory credentials are environment-only via the
  derived variable `ROUTER_ADVISORY_<PROVIDER>_KEY_<ALIAS>` (for example,
  `ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY`). Chat provider keys are never reused or
  used as a fallback.
- **Dedicated project:** Always use a separate Google project with no billing
  account attached for advisory calls.

## How to disable

- **Per client:** Add the client identifier (or `"unidentified"` for unlabeled
  or malformed callers) to `advisory.disabled_clients` and restart.
- **Deployment-wide:** Remove the `advisory` block from `config.yaml` and
  restart. No advisory credential is required once the block is removed.

## Explicit non-goals

Exploratory rubric-style scoring of model responses is **out of scope** for M8.
If added in a future milestone, it must remain off by default, quota-guarded, and
subject to these same privacy controls.
