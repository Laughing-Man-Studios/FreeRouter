# Provider Eligibility Checklist: OpenRouter

- **Template:** `src/free_router/providers/template_definitions/openrouter.yaml`
- **Protocol:** `openai_compatible`
- **Status:** `draft` (unverified; pending credentials and TOS evaluation)
- **TOS URL:** `https://openrouter.ai/terms`
- **Compliance Mode:** Conservative (`pooling_policy: unknown`, max 2 keys in code via `_KEY_CAP_DEFAULT`, 1,000 ms pacing floor)

## ROADMAP.md §2 Principle 8 Checklist

1. **Supported free-tier models:** Pending credentials and `/v1/models` check (strictly `$0` free models only).
2. **Request and token limits:** Unverified; template carries `placeholder` 20 req/60s rolling limit.
3. **Reset and cooldown behavior:** Unverified.
4. **Supported request capabilities:** Unverified (`provenance: assumed`).
5. **Streaming support:** Unverified (`provenance: assumed`).
6. **Tool/function-calling support:** Unverified (`provenance: assumed`).
7. **Provider-specific differences / quirks:** `base_url: https://openrouter.ai/api`. Optional safe attribution headers (`HTTP-Referer`, `X-Title`) are allowlisted.
8. **Terms of service (API-key pooling & automated usage):** Pending review; remains `pooling_policy: unknown` with conservative cap (2) and pacing floor (1,000 ms).
