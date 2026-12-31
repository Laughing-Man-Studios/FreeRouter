"""Hermetic unit tests for AdvisoryUtilityResource isolation and $0 controls."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pydantic import SecretStr

from free_router.advisory import (
    AdvisoryKeyPool,
    AdvisorySkipReason,
    AdvisoryUtilityResource,
    DecisionAuthError,
    DecisionNonFreeTierError,
    DecisionProviderError,
    DecisionQuestion,
    DecisionQuotaExhaustedError,
    DecisionRequest,
    DecisionResponse,
    DecisionTimeoutError,
    DecisionUsage,
    FallbackTrigger,
    QuestionAnswer,
)
from free_router.core.config import AdvisoryConfig, QuestionDefinition, QuestionSet
from free_router.providers.base import supported_providers
from free_router.quota.dimensions import DimensionResource, Provenance, QuotaDimension, WindowReset
from free_router.quota.tracker import ADVISORY_QUOTA_NAMESPACE, QuotaTracker, is_advisory_quota_row


class _FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _FakeClient:
    def __init__(self, outcomes: Sequence[DecisionResponse | Exception]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[tuple[str, str]] = []

    async def evaluate(self, request: DecisionRequest, api_key: SecretStr) -> DecisionResponse:
        self.calls.append((request.model, api_key.get_secret_value()))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _questions() -> tuple[DecisionQuestion, ...]:
    return (
        DecisionQuestion(
            id="task_type",
            prompt="Classify.",
            options=("coding", "agentic_tool_use", "chat_summarization", "extraction", "other"),
        ),
        DecisionQuestion(id="difficulty", prompt="Difficulty?", options=("1", "2", "3", "4", "5")),
        DecisionQuestion(id="deep_reasoning_needed", prompt="Reasoning?", options=("no", "yes")),
    )


def _ok_response(model: str = "gemini-decision-2") -> DecisionResponse:
    return DecisionResponse(
        model_version=model,
        answers=(
            QuestionAnswer(
                question_id="task_type",
                option_probabilities={
                    "coding": 1.0,
                    "agentic_tool_use": 0.0,
                    "chat_summarization": 0.0,
                    "extraction": 0.0,
                    "other": 0.0,
                },
                confidence=0.9,
            ),
            QuestionAnswer(
                question_id="difficulty",
                option_probabilities={"1": 0.0, "2": 1.0, "3": 0.0, "4": 0.0, "5": 0.0},
                confidence=0.8,
            ),
            QuestionAnswer(
                question_id="deep_reasoning_needed",
                option_probabilities={"no": 1.0, "yes": 0.0},
                confidence=0.85,
            ),
        ),
        usage=DecisionUsage(input_tokens=10),
    )


def _config(*, limit: float = 10.0, fallback: bool = True) -> AdvisoryConfig:
    qs = QuestionSet(
        version="v1",
        questions=[
            QuestionDefinition(id=q.id, prompt=q.prompt, options=list(q.options))
            for q in _questions()
        ],
    )
    dim = QuotaDimension(
        resource=DimensionResource.REQUESTS,
        limit=limit,
        window_seconds=60.0,
        reset=WindowReset.ROLLING,
        provenance=Provenance.PUBLISHED,
    )
    return AdvisoryConfig(
        provider="google",
        model="gemini-decision-2",
        fallback_model="gemini-decision-1" if fallback else None,
        key_aliases=["primary", "secondary"],
        quota=[dim],
        fallback_quota=[dim] if fallback else None,
        question_set=qs,
        breaker_failure_threshold=2,
        breaker_cooldown_seconds=30.0,
    )


def _creds() -> dict[str, SecretStr]:
    return {
        "primary": SecretStr("adv-primary-secret"),
        "secondary": SecretStr("adv-secondary-secret"),
    }


def test_key_pool_lru_suspension_and_redaction() -> None:
    pool = AdvisoryKeyPool(_creds())
    assert pool.select() is not None
    assert pool.select()[0] == "primary"  # type: ignore[index]
    pool.mark_used("primary")
    assert pool.select()[0] == "secondary"  # type: ignore[index]
    pool.suspend("secondary")
    assert pool.select()[0] == "primary"  # type: ignore[index]
    pool.suspend("primary")
    assert pool.select() is None
    assert "adv-primary-secret" not in repr(pool)


async def test_aliases_share_project_bucket_and_persist_isolated() -> None:
    clock = _FakeClock()
    client = _FakeClient([_ok_response()])
    res = AdvisoryUtilityResource(
        config=_config(limit=1.0, fallback=False),
        credentials=_creds(),
        client=client,
        clock=clock,
    )
    r1 = await res.evaluate(input_text="hello", questions=_questions())
    assert r1.ok is True
    # Second call uses secondary alias but shares the same 1-req project bucket -> exhausted.
    r2 = await res.evaluate(input_text="hello", questions=_questions())
    assert r2.ok is False
    assert r2.skip_reason is AdvisorySkipReason.QUOTA_EXHAUSTED
    assert len(client.calls) == 1

    # Exported rows sit under reserved advisory namespace and chat restore excludes them.
    rows = res.export_windows()
    assert rows and all(is_advisory_quota_row(row) for row in rows)
    chat_tracker = QuotaTracker({})
    restored_chat = chat_tracker.import_windows(rows, exclude_providers=(ADVISORY_QUOTA_NAMESPACE,))
    assert restored_chat == 0

    # New advisory resource restores consumed quota across restart.
    res_restarted = AdvisoryUtilityResource(
        config=_config(limit=1.0, fallback=False),
        credentials=_creds(),
        client=_FakeClient([_ok_response()]),
        clock=clock,
    )
    assert res_restarted.import_windows(rows) == 1
    r3 = await res_restarted.evaluate(input_text="hello", questions=_questions())
    assert r3.ok is False
    assert r3.skip_reason is AdvisorySkipReason.QUOTA_EXHAUSTED


async def test_quota_fallback_triggers_once_on_quota_only() -> None:
    clock = _FakeClock()
    # Primary raises typed quota error -> single Decision 1 fallback succeeds.
    client = _FakeClient(
        [
            DecisionQuotaExhaustedError("429", retry_after=10.0),
            _ok_response("gemini-decision-1"),
        ]
    )
    res = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=True),
        credentials=_creds(),
        client=client,
        fallback_enabled=True,
        clock=clock,
    )
    r1 = await res.evaluate(input_text="hi", questions=_questions())
    assert r1.ok is True
    assert r1.model_used == "gemini-decision-1"
    assert r1.quota_fallback_used is True
    assert r1.fallback_trigger is FallbackTrigger.PRIMARY_QUOTA_ERROR
    assert [m for m, _ in client.calls] == ["gemini-decision-2", "gemini-decision-1"]

    # Non-quota failures never trigger fallback.
    for exc in (DecisionTimeoutError("t"), DecisionProviderError("500"), DecisionAuthError("401")):
        c = _FakeClient([exc])
        r = AdvisoryUtilityResource(
            config=_config(limit=5.0, fallback=True),
            credentials=_creds(),
            client=c,
            fallback_enabled=True,
            clock=clock,
        )
        out = await r.evaluate(input_text="hi", questions=_questions())
        assert out.ok is False
        assert out.quota_fallback_used is False
        assert len(c.calls) == 1


async def test_shared_dimensions_prevent_phantom_fallback_capacity() -> None:
    clock = _FakeClock()
    shared = (
        QuotaDimension(
            resource=DimensionResource.REQUESTS,
            limit=1.0,
            window_seconds=60.0,
            reset=WindowReset.ROLLING,
            provenance=Provenance.PUBLISHED,
        ),
    )
    client = _FakeClient([DecisionQuotaExhaustedError("429"), _ok_response("gemini-decision-1")])
    res = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=True),
        credentials=_creds(),
        client=client,
        fallback_enabled=True,
        shared_dimensions=shared,
        clock=clock,
    )
    out = await res.evaluate(input_text="hi", questions=_questions())
    assert out.ok is False
    assert out.skip_reason is AdvisorySkipReason.QUOTA_EXHAUSTED
    # Shared bucket was spent by the primary attempt, so fallback is blocked.
    assert [m for m, _ in client.calls] == ["gemini-decision-2"]


async def test_breaker_and_tier_latch() -> None:
    clock = _FakeClock()
    client = _FakeClient(
        [
            DecisionProviderError("err1"),
            DecisionProviderError("err2"),
            _ok_response(),
        ]
    )
    res = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=False),
        credentials=_creds(),
        client=client,
        clock=clock,
    )
    assert (await res.evaluate(input_text="a", questions=_questions())).breaker_opened is False
    assert (await res.evaluate(input_text="a", questions=_questions())).breaker_opened is True
    # Open breaker skips without calling client.
    blocked = await res.evaluate(input_text="a", questions=_questions())
    assert blocked.skip_reason is AdvisorySkipReason.BREAKER_OPEN
    assert len(client.calls) == 2

    # Advance past cooldown -> half-open probe succeeds and closes breaker.
    clock.now += 31.0
    recovered = await res.evaluate(input_text="a", questions=_questions())
    assert recovered.ok is True

    # Non-free-tier indication latches stage permanently off.
    latch_client = _FakeClient([DecisionNonFreeTierError("paid")])
    latch_res = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=True),
        credentials=_creds(),
        client=latch_client,
        fallback_enabled=True,
        clock=clock,
    )
    first = await latch_res.evaluate(input_text="a", questions=_questions())
    assert first.skip_reason is AdvisorySkipReason.NON_FREE_TIER
    assert first.tier_latched is True
    second = await latch_res.evaluate(input_text="a", questions=_questions())
    assert second.skip_reason is AdvisorySkipReason.NON_FREE_TIER
    assert len(latch_client.calls) == 1


def test_decision_model_not_in_chat_providers() -> None:
    from free_router.core.capabilities import RequestRequirements, resolve_target
    from free_router.core.config import Capabilities, CapabilityValue, Config, ModelConfig
    from free_router.core.exceptions import UnsupportedModelError

    providers: Any = supported_providers()
    assert "advisory" not in providers
    assert "gemini-decision-2" not in providers
    assert "gemini-decision-1" not in providers

    chat_cfg = Config(
        models=[
            ModelConfig(
                id="google/gemini-3.5-flash-lite",
                provider="google",
                provider_id="gemini-3.5-flash-lite",
                capabilities=Capabilities(
                    context_window=CapabilityValue[int](
                        value=100000, provenance="published", source="docs 2026"
                    ),
                    supports_streaming=CapabilityValue[bool](value=True, provenance="assumed"),
                    supports_tools=CapabilityValue[bool](value=True, provenance="assumed"),
                    supports_vision=CapabilityValue[bool](value=False, provenance="assumed"),
                    supports_json_schema=CapabilityValue[bool](value=True, provenance="assumed"),
                ),
            )
        ],
        advisory=_config(limit=5.0, fallback=True),
    )
    reqs = RequestRequirements(
        input_tokens=10,
        reserved_output=10,
        requires_streaming=False,
        requires_tools=False,
        requires_vision=False,
        requires_json_schema=False,
    )
    for model_id in ("gemini-decision-2", "gemini-decision-1", "google/gemini-decision-2"):
        try:
            resolve_target(chat_cfg, reqs, model_id)
        except UnsupportedModelError:
            pass
        else:
            raise AssertionError(f"decision model {model_id} must not resolve as a chat model")


async def test_default_fallback_disabled_and_failed_fallback_flag() -> None:
    clock = _FakeClock()
    # Default fallback_enabled=False never calls Decision 1 even if fallback_model is configured.
    c_default = _FakeClient([DecisionQuotaExhaustedError("429"), _ok_response("gemini-decision-1")])
    r_default = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=True),
        credentials=_creds(),
        client=c_default,
        clock=clock,
    )
    out = await r_default.evaluate(input_text="hi", questions=_questions())
    assert out.ok is False
    assert out.quota_fallback_used is False
    assert [m for m, _ in c_default.calls] == ["gemini-decision-2"]

    # When fallback is enabled and fails, quota_fallback_used must be False.
    c_fail = _FakeClient([DecisionQuotaExhaustedError("429"), DecisionTimeoutError("timeout")])
    r_fail = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=True),
        credentials=_creds(),
        client=c_fail,
        fallback_enabled=True,
        clock=clock,
    )
    out_fail = await r_fail.evaluate(input_text="hi", questions=_questions())
    assert out_fail.ok is False
    assert out_fail.skip_reason is AdvisorySkipReason.TIMEOUT
    assert out_fail.quota_fallback_used is False
    assert out_fail.fallback_trigger is FallbackTrigger.PRIMARY_QUOTA_ERROR
    assert out_fail.model_used == "gemini-decision-1"


async def test_half_open_breaker_releases_probe_on_quota_skip() -> None:
    clock = _FakeClock()
    client = _FakeClient(
        [
            DecisionProviderError("e1"),
            DecisionProviderError("e2"),
            DecisionQuotaExhaustedError("429", retry_after=5.0),
            _ok_response(),
        ]
    )
    res = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=False),
        credentials=_creds(),
        client=client,
        clock=clock,
    )
    await res.evaluate(input_text="a", questions=_questions())
    await res.evaluate(input_text="a", questions=_questions())
    # Breaker is open; advance past cooldown -> half-open probe hits 429 quota error.
    clock.now += 31.0
    q = await res.evaluate(input_text="a", questions=_questions())
    assert q.skip_reason is AdvisorySkipReason.QUOTA_EXHAUSTED
    # Probe must have been released so a later call after primary cooldown can succeed.
    clock.now += 61.0
    ok = await res.evaluate(input_text="a", questions=_questions())
    assert ok.ok is True


async def test_shared_reservation_cancelled_when_model_bucket_full() -> None:
    clock = _FakeClock()
    shared = (
        QuotaDimension(
            resource=DimensionResource.REQUESTS,
            limit=5.0,
            window_seconds=60.0,
            reset=WindowReset.ROLLING,
            provenance=Provenance.PUBLISHED,
        ),
    )
    client = _FakeClient([_ok_response()])
    res = AdvisoryUtilityResource(
        config=_config(limit=1.0, fallback=False),
        credentials=_creds(),
        client=client,
        shared_dimensions=shared,
        clock=clock,
    )
    assert (await res.evaluate(input_text="a", questions=_questions())).ok is True
    # Model bucket is now full (1/1); shared bucket still has 4/5 remaining.
    assert (await res.evaluate(input_text="a", questions=_questions())).skip_reason is (
        AdvisorySkipReason.QUOTA_EXHAUSTED
    )
    # Shared bucket must still reflect only the 1 dispatched request, not 2.
    used_shared = res.quota.used(
        ADVISORY_QUOTA_NAMESPACE, "google:__shared__", DimensionResource.REQUESTS
    )
    assert used_shared == 1.0


async def test_response_tier_hint_non_free_latches_stage() -> None:
    clock = _FakeClock()
    non_free_resp = _ok_response().model_copy(update={"tier_hint": "non_free"})
    client = _FakeClient([non_free_resp])
    res = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=True),
        credentials=_creds(),
        client=client,
        fallback_enabled=True,
        clock=clock,
    )
    first = await res.evaluate(input_text="a", questions=_questions())
    assert first.ok is False
    assert first.skip_reason is AdvisorySkipReason.NON_FREE_TIER
    assert first.tier_latched is True
    assert res.tier_latched is True
    second = await res.evaluate(input_text="a", questions=_questions())
    assert second.skip_reason is AdvisorySkipReason.NON_FREE_TIER
    assert len(client.calls) == 1


async def test_local_primary_gate_fallback_succeeds_once() -> None:
    client = _FakeClient([_ok_response(), _ok_response("gemini-decision-1")])
    res = AdvisoryUtilityResource(
        config=_config(limit=1.0, fallback=True),
        credentials=_creds(),
        client=client,
        fallback_enabled=True,
        clock=_FakeClock(),
    )
    assert (await res.evaluate(input_text="hi", questions=_questions())).ok is True
    out = await res.evaluate(input_text="hi", questions=_questions())
    assert out.ok is True
    assert out.model_used == "gemini-decision-1"
    assert out.quota_fallback_used is True
    assert out.fallback_trigger is FallbackTrigger.PRIMARY_QUOTA_GATE


async def test_unexpected_client_error_fails_open_and_predispatch_cancels() -> None:
    client = _FakeClient([RuntimeError("boom-sentinel")])
    res = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=False),
        credentials=_creds(),
        client=client,
        clock=_FakeClock(),
    )
    out = await res.evaluate(input_text="hi", questions=_questions())
    assert out.ok is False
    assert out.skip_reason is AdvisorySkipReason.PROVIDER_ERROR
    assert "boom-sentinel" not in str(out)
    # Pre-dispatch validation failure (empty questions) must cancel, not leak.
    res2 = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=False),
        credentials=_creds(),
        client=_FakeClient([]),
        clock=_FakeClock(),
    )
    out2 = await res2.evaluate(input_text="hi", questions=())
    assert out2.ok is False
    assert (
        res2.quota.used(
            ADVISORY_QUOTA_NAMESPACE, "google:gemini-decision-2", DimensionResource.REQUESTS
        )
        == 0.0
    )


async def test_main_restore_and_snapshot_wire_advisory_disjointly() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from free_router.api.main import _quota_snapshot, _restore_quota_state

    clock = _FakeClock()
    res = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=False),
        credentials=_creds(),
        client=_FakeClient([_ok_response()]),
        clock=clock,
    )
    await res.evaluate(input_text="a", questions=_questions())
    adv_rows = res.export_windows()
    assert len(adv_rows) == 1

    fake_dispatcher = MagicMock()
    fake_dispatcher.quota = QuotaTracker({})
    fake_dispatcher.cooldown = MagicMock()
    fake_dispatcher.cooldown.import_cooldowns.return_value = 0
    fake_dispatcher.breaker = MagicMock()
    fake_dispatcher.breaker.import_status.return_value = 0
    fake_dispatcher.key_manager = MagicMock()
    fake_dispatcher.key_manager.import_key_state = AsyncMock(return_value=0)
    fake_dispatcher.key_manager.export_key_state.return_value = []

    windows, _keys = _quota_snapshot(fake_dispatcher, advisory_resource=res)
    assert any(is_advisory_quota_row(row) for row in windows)

    fake_store = MagicMock()
    fake_store.load_windows = AsyncMock(return_value=adv_rows)
    fake_store.load_cooldowns = AsyncMock(return_value=[])
    fake_store.load_model_status = AsyncMock(return_value=[])
    fake_store.load_key_state = AsyncMock(return_value=[])

    res2 = AdvisoryUtilityResource(
        config=_config(limit=5.0, fallback=False),
        credentials=_creds(),
        client=_FakeClient([_ok_response()]),
        clock=clock,
    )
    report = await _restore_quota_state(fake_store, fake_dispatcher, advisory_resource=res2)
    assert report.windows == 1
    assert (
        res2.quota.used(
            ADVISORY_QUOTA_NAMESPACE, "google:gemini-decision-2", DimensionResource.REQUESTS
        )
        == 1.0
    )
