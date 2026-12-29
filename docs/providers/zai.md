# Provider Eligibility Checklist: Z.ai

- **Template:** `src/free_router/providers/template_definitions/zai.yaml`
- **Protocol:** `openai_compatible` (subject to wire-format verification; promote to `custom` if incompatible)
- **Status:** `draft` (unverified; pending credentials and TOS evaluation)
- **TOS URL:** `https://z.ai/terms`
- **Compliance Mode:** Conservative (`pooling_policy: unknown`, max 2 keys in code via `_KEY_CAP_DEFAULT`, 1,000 ms pacing floor)

## ROADMAP.md §2 Principle 8 Checklist

1. **Supported free-tier models:** Pending credentials and official docs verification.
2. **Request and token limits:** Unverified; template carries `placeholder` 20 req/60s rolling limit.
3. **Reset and cooldown behavior:** Unverified.
4. **Supported request capabilities:** Unverified (`provenance: assumed`).
5. **Streaming support:** Unverified (`provenance: assumed`).
6. **Tool/function-calling support:** Unverified (`provenance: assumed`).
7. **Provider-specific differences / quirks:** `base_url: https://api.z.ai/api/paas/v4`, `chat_path: /chat/completions`, `models_path: /models`. Confirm exact endpoint contract before enabling.
8. **Terms of service (API-key pooling & automated usage):** Pending review; remains `pooling_policy: unknown` with conservative cap (2) and pacing floor (1,000 ms).
