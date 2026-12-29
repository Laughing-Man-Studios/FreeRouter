# Provider Eligibility Checklist: Cerebras

- **Template:** `src/free_router/providers/template_definitions/cerebras.yaml`
- **Protocol:** `openai_compatible`
- **Status:** `draft` (pending live free-tier validation and TOS review)
- **TOS URL:** `https://www.cerebras.ai/terms-of-service`
- **Compliance Mode:** Conservative (`pooling_policy: unknown`, max 2 keys in code via `_KEY_CAP_DEFAULT`, 1,000 ms pacing floor)

## ROADMAP.md §2 Principle 8 Checklist

1. **Supported free-tier models:** Pending live `/v1/models` verification.
2. **Request and token limits:** Unverified; template carries `placeholder` 30 req/60s rolling limit until confirmed from docs/console.
3. **Reset and cooldown behavior:** Rolling windows and standard `Retry-After` expected; confirm headers during live validation.
4. **Supported request capabilities:** Unverified; template defaults use `provenance: assumed`.
5. **Streaming support:** Expected SSE streaming (`stream: true`); confirm via health check `streaming` stage.
6. **Tool/function-calling support:** Expected OpenAI-compatible; confirm via health check `tool_calling` stage.
7. **Provider-specific differences / quirks:** `base_url: https://api.cerebras.ai`, `chat_path: /v1/chat/completions`, `models_path: /v1/models`.
8. **Terms of service (API-key pooling & automated usage):** Not yet reviewed; remains `pooling_policy: unknown` with conservative cap (2) and pacing floor (1,000 ms).
