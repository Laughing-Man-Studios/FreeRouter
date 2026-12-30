# Provider Eligibility Checklist: Cerebras

- **Template:** `src/free_router/providers/template_definitions/cerebras.yaml`
- **Protocol:** `openai_compatible`
- **Status:** `draft` (pending live free-tier validation and TOS review)
- **TOS URL:** `https://www.cerebras.ai/terms-of-service`
- **Compliance Mode:** Conservative (`pooling_policy: unknown`, max 2 keys in code via `_KEY_CAP_DEFAULT`, 1,000 ms pacing floor)

## ROADMAP.md §2 Principle 8 Checklist

1. **Supported free-tier models:** Live `/v1/models` returned 3 models on 2026-12-29: `gpt-oss-120b`, `inkling-2-small`, `qwen-3.8-27b`.
2. **Request and token limits:** Unverified; template carries `placeholder` 30 req/60s rolling limit until confirmed from docs/console.
3. **Reset and cooldown behavior:** Rolling windows and standard `Retry-After` expected; not yet observed under 429.
4. **Supported request capabilities:** Unverified; template defaults use `provenance: assumed`.
5. **Streaming support:** Live probe on `qwen-3.8-27b` returned HTTP `402` (Payment Required) on 2026-12-29.
6. **Tool/function-calling support:** Live probe on `qwen-3.8-27b` returned HTTP `402` (Payment Required) on 2026-12-29.
7. **Provider-specific differences / quirks:** `base_url: https://api.cerebras.ai`, `chat_path: /v1/chat/completions`, `models_path: /v1/models`. Account/key returned `402` on unary, streaming, and tool probes (2026-12-29); remains `draft` until free-tier access is confirmed.
8. **Terms of service (API-key pooling & automated usage):** Not yet reviewed; remains `pooling_policy: unknown` with conservative cap (2) and pacing floor (1,000 ms).
