# Provider Eligibility Checklist: Groq

- **Template:** `src/free_router/providers/template_definitions/groq.yaml`
- **Protocol:** `openai_compatible`
- **Status:** `validated` (live-validated 2026-12-29; TOS review still pending)
- **TOS URL:** `https://groq.com/terms-of-use/`
- **Compliance Mode:** Conservative (`pooling_policy: unknown`, max 2 keys in code via `_KEY_CAP_DEFAULT`, 1,000 ms pacing floor)

## ROADMAP.md §2 Principle 8 Checklist

1. **Supported free-tier models:** Live `/v1/models` returned 11 models on 2026-12-29 (sample: `openai/gpt-oss-120b`, `openai/gpt-oss-20b`, `openai/gpt-oss-safeguard-20b`, `whisper-large-v3`, `whisper-large-v3-turbo`, `allam-2-7b`, `meta-llama/llama-prompt-guard-2-86m`, `canopylabs/orpheus-arabic-saudi`).
2. **Request and token limits:** Unverified; template carries `placeholder` 30 req/60s rolling limit until confirmed from docs/console.
3. **Reset and cooldown behavior:** Rolling windows and standard `Retry-After` expected; confirm headers under 429 load.
4. **Supported request capabilities:** Streaming and tool calling verified live on `openai/gpt-oss-20b` (2026-12-29); `context_window`, `supports_vision`, and `supports_json_schema` remain `assumed`.
5. **Streaming support:** **PASS** — `stream: true, include_usage: true` returned 3 SSE chunks with `finish_reason=stop` in 897 ms (2026-12-29).
6. **Tool/function-calling support:** **PASS** — returned 1 tool call with `finish_reason=tool_calls` in 1,049 ms (2026-12-29).
7. **Provider-specific differences / quirks:** `base_url: https://api.groq.com/openai`, `chat_path: /v1/chat/completions`, `models_path: /v1/models`. Unary completion (`openai/gpt-oss-20b`) passed in 349 ms (`prompt=75, completion=29, total=104`).
8. **Terms of service (API-key pooling & automated usage):** Not yet reviewed; remains `pooling_policy: unknown` with conservative cap (2) and pacing floor (1,000 ms).
