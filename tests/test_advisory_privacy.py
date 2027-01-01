"""Hermetic privacy boundary & tool-loop cache reuse tests (T142)."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from pydantic import SecretStr

from free_router.advisory import (
    AdvisoryInputPipeline,
    AdvisorySignalCache,
    AdvisorySkipReason,
    AdvisoryUtilityResource,
    DecisionProviderError,
    DecisionQuotaExhaustedError,
    DecisionRequest,
    DecisionResponse,
    FallbackTrigger,
    QuestionAnswer,
)
from free_router.core.config import AdvisoryConfig, QuestionDefinition, QuestionSet
from free_router.core.logging import JsonFormatter
from free_router.quota.dimensions import DimensionResource, Provenance, QuotaDimension, WindowReset


class _FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _RecordingClient:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.seen_inputs: list[str] = []
        self.seen_models: list[str] = []
        self.tier_hint = "unknown"

    async def evaluate(self, request: DecisionRequest, api_key: SecretStr) -> DecisionResponse:
        self.seen_inputs.append(request.input_text)
        self.seen_models.append(request.model)
        if self.error is not None:
            raise self.error
        return DecisionResponse(
            model_version=request.model,
            tier_hint=self.tier_hint,  # type: ignore[arg-type]
            answers=(
                QuestionAnswer(
                    question_id="task_type",
                    option_probabilities={"coding": 0.8, "other": 0.2},
                    confidence=0.8,
                ),
            ),
        )


class _QuotaThenFallbackClient(_RecordingClient):
    async def evaluate(self, request: DecisionRequest, api_key: SecretStr) -> DecisionResponse:
        self.seen_inputs.append(request.input_text)
        self.seen_models.append(request.model)
        if request.model == "gemini-decision-2":
            raise DecisionQuotaExhaustedError("429", retry_after=10.0)
        return DecisionResponse(
            model_version=request.model,
            answers=(
                QuestionAnswer(
                    question_id="task_type",
                    option_probabilities={"coding": 0.8, "other": 0.2},
                    confidence=0.8,
                ),
            ),
        )


def _config(
    *, max_input_chars: int = 200, max_system_chars: int = 20, fallback: bool = False
) -> AdvisoryConfig:
    dim = QuotaDimension(
        resource=DimensionResource.REQUESTS,
        limit=10.0,
        window_seconds=60.0,
        reset=WindowReset.ROLLING,
        provenance=Provenance.PUBLISHED,
    )
    return AdvisoryConfig(
        provider="google",
        model="gemini-decision-2",
        fallback_model="gemini-decision-1" if fallback else None,
        quota=[dim],
        fallback_quota=[dim] if fallback else None,
        question_set=QuestionSet(
            version="v1-privacy",
            questions=[
                QuestionDefinition(
                    id="task_type",
                    prompt="Classify.",
                    options=["coding", "other"],
                )
            ],
        ),
        max_input_chars=max_input_chars,
        max_system_chars=max_system_chars,
        cache_ttl_seconds=30.0,
        cache_max_entries=16,
    )


async def test_agentic_tool_loop_reuses_cached_classification_until_user_or_ttl_changes() -> None:
    clock = _FakeClock(10.0)
    cfg = _config()
    client = _RecordingClient()
    resource = AdvisoryUtilityResource(
        config=cfg,
        credentials={"primary": SecretStr("sk-secret-sentinel")},
        client=client,
        clock=clock,
    )
    cache = AdvisorySignalCache(ttl_seconds=30.0, max_entries=16, clock=clock)
    pipeline = AdvisoryInputPipeline(config=cfg, resource=resource, cache=cache)

    turn1 = [
        {"role": "system", "content": "SYS_KEEP"},
        {"role": "user", "content": "Fix the bug."},
    ]
    r1 = await pipeline.evaluate(messages=turn1, raw_client_id="openhands")
    assert r1.ok is True
    assert r1.cache_hit is False
    assert len(client.seen_inputs) == 1

    # Turn 2 appends assistant tool call and tool output without a new user turn.
    turn2 = [
        *turn1,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "sh", "arguments": '{"cmd":"TOOL_ARG_SENTINEL"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "TOOL_OUT_SENTINEL"},
    ]
    r2 = await pipeline.evaluate(messages=turn2, raw_client_id="openhands")
    assert r2.ok is True
    assert r2.cache_hit is True
    assert len(client.seen_inputs) == 1

    # Turn 3 introduces a new user message -> cache miss.
    turn3 = [*turn2, {"role": "user", "content": "Now run the tests."}]
    r3 = await pipeline.evaluate(messages=turn3, raw_client_id="openhands")
    assert r3.ok is True
    assert r3.cache_hit is False
    assert len(client.seen_inputs) == 2

    # Advancing past TTL causes a fresh call for the same turn.
    clock.now += 31.0
    r4 = await pipeline.evaluate(messages=turn3, raw_client_id="openhands")
    assert r4.ok is True
    assert r4.cache_hit is False
    assert len(client.seen_inputs) == 3


async def test_oversized_and_missing_text_and_failures_are_never_cached() -> None:
    cfg = _config(max_input_chars=10, max_system_chars=0)
    client = _RecordingClient(error=DecisionProviderError("safe provider error"))
    resource = AdvisoryUtilityResource(
        config=cfg,
        credentials={"primary": SecretStr("sk-secret")},
        client=client,
    )
    pipeline = AdvisoryInputPipeline(config=cfg, resource=resource)

    missing = await pipeline.evaluate(
        messages=[{"role": "system", "content": "only system"}], raw_client_id=None
    )
    assert missing.skip_reason is AdvisorySkipReason.NO_USER_TEXT

    oversized = await pipeline.evaluate(
        messages=[{"role": "user", "content": "0123456789ABCDEF"}], raw_client_id=None
    )
    assert oversized.skip_reason is AdvisorySkipReason.INPUT_TOO_LARGE
    assert len(client.seen_inputs) == 0
    assert len(pipeline.cache) == 0

    failed = await pipeline.evaluate(
        messages=[{"role": "user", "content": "short"}], raw_client_id=None
    )
    assert failed.ok is False
    assert failed.skip_reason is AdvisorySkipReason.PROVIDER_ERROR
    assert len(client.seen_inputs) == 1
    assert len(pipeline.cache) == 0


async def test_sentinels_absent_from_outbound_request_cache_results_and_json_logs() -> None:
    user_sentinel = "USER_EXCERPT_SENTINEL"
    sys_overflow_sentinel = "SYSTEM_OVERFLOW_SENTINEL"
    excluded_sentinels: Sequence[str] = (
        "EARLIER_TURN_SENTINEL",
        "TOOL_OUTPUT_SENTINEL",
        "FILE_CONTENT_SENTINEL",
        "MALFORMED_CLIENT_HEADER_SENTINEL",
        "SECRET_API_KEY_SENTINEL",
        sys_overflow_sentinel,
    )
    cfg = _config(max_input_chars=200, max_system_chars=12)
    client = _RecordingClient()
    resource = AdvisoryUtilityResource(
        config=cfg,
        credentials={"primary": SecretStr("SECRET_API_KEY_SENTINEL")},
        client=client,
    )
    pipeline = AdvisoryInputPipeline(config=cfg, resource=resource)

    messages = [
        {"role": "system", "content": f"SYS_HEAD_OK {sys_overflow_sentinel}"},
        {"role": "user", "content": "EARLIER_TURN_SENTINEL"},
        {"role": "tool", "tool_call_id": "t1", "content": "TOOL_OUTPUT_SENTINEL"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_sentinel},
                {"type": "file", "file": {"data": "FILE_CONTENT_SENTINEL"}},
            ],
        },
    ]

    result = await pipeline.evaluate(
        messages=messages,
        raw_client_id="bad\nMALFORMED_CLIENT_HEADER_SENTINEL",
    )
    assert result.ok is True
    assert result.client_id == "unidentified"
    assert len(client.seen_inputs) == 1

    # Excluded sentinels never reach the outbound decision-model client.
    for sentinel in excluded_sentinels:
        assert sentinel not in client.seen_inputs[0]

    # Neither user excerpt nor excluded sentinels appear in result or cache.
    serialized_result = str(result.model_dump())
    for sentinel in (*excluded_sentinels, user_sentinel):
        assert sentinel not in serialized_result
        assert sentinel not in repr(pipeline.cache)

    # JsonFormatter drops non-allowlisted extra fields even if a caller passes them.
    formatter = JsonFormatter()
    record = logging.LogRecord(
        name="free_router.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="advisory_evaluated",
        args=(),
        exc_info=None,
    )
    record.event = "advisory_evaluated"
    record.excerpt = user_sentinel
    record.client_header = "MALFORMED_CLIENT_HEADER_SENTINEL"
    record.secret = "SECRET_API_KEY_SENTINEL"
    line = formatter.format(record)
    for sentinel in (*excluded_sentinels, user_sentinel):
        assert sentinel not in line


async def test_non_free_tier_latch_bypasses_cache_hits() -> None:
    cfg = _config()
    client = _RecordingClient()
    resource = AdvisoryUtilityResource(
        config=cfg,
        credentials={"primary": SecretStr("sk-secret")},
        client=client,
    )
    pipeline = AdvisoryInputPipeline(config=cfg, resource=resource)

    first = await pipeline.evaluate(
        messages=[{"role": "user", "content": "alpha"}], raw_client_id=None
    )
    assert first.ok is True
    assert first.cache_hit is False

    client.tier_hint = "non_free"
    latched = await pipeline.evaluate(
        messages=[{"role": "user", "content": "beta"}], raw_client_id=None
    )
    assert latched.ok is False
    assert latched.skip_reason is AdvisorySkipReason.NON_FREE_TIER
    assert latched.tier_latched is True
    assert resource.tier_latched is True

    # Cached excerpt "alpha" must not be reused once latched.
    again = await pipeline.evaluate(
        messages=[{"role": "user", "content": "alpha"}], raw_client_id=None
    )
    assert again.ok is False
    assert again.cache_hit is False
    assert again.skip_reason is AdvisorySkipReason.NON_FREE_TIER
    assert again.tier_latched is True
    assert again.answers == ()
    assert len(client.seen_inputs) == 2


async def test_cache_hit_retains_fallback_trigger() -> None:
    cfg = _config(fallback=True)
    client = _QuotaThenFallbackClient()
    resource = AdvisoryUtilityResource(
        config=cfg,
        credentials={"primary": SecretStr("sk-secret")},
        client=client,
        fallback_enabled=True,
    )
    pipeline = AdvisoryInputPipeline(config=cfg, resource=resource)

    first = await pipeline.evaluate(
        messages=[{"role": "user", "content": "alpha"}], raw_client_id=None
    )
    assert first.ok is True
    assert first.cache_hit is False
    assert first.model_used == "gemini-decision-1"
    assert first.quota_fallback_used is True
    assert first.fallback_trigger is FallbackTrigger.PRIMARY_QUOTA_ERROR
    assert client.seen_models == ["gemini-decision-2", "gemini-decision-1"]

    hit = await pipeline.evaluate(
        messages=[{"role": "user", "content": "alpha"}], raw_client_id=None
    )
    assert hit.ok is True
    assert hit.cache_hit is True
    assert hit.model_used == "gemini-decision-1"
    assert hit.quota_fallback_used is True
    assert hit.fallback_trigger is FallbackTrigger.PRIMARY_QUOTA_ERROR
    assert len(client.seen_models) == 2
