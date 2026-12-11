"""Wiring tests for the M5 observation pipeline (T093–T099).

These tests pin the acceptance-critical behaviour:

- exactly one terminal observation per dispatched request, even after retries;
- no observation for a request refused before dispatch;
- structural invalidity becomes ``invalid_response``, not ``success``;
- client aborts are recorded as ``client_aborted``;
- unary and streaming paths agree on the same synthetic outcome;
- telemetry never changes the response, and a full queue drops without blocking.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from free_router.api import stream_dispatch
from free_router.core.config import DispatchConfig, TelemetryConfig
from free_router.core.dispatch import Dispatcher
from free_router.core.exceptions import ProviderRateLimitError, ProviderServerError
from free_router.core.normalization import (
    NormalizedChunk,
    NormalizedRequest,
    NormalizedResponse,
    TokenUsage,
    ToolCall,
)
from free_router.core.telemetry import EstimateState, Observation, Outcome, TelemetryRecorder
from free_router.keys.manager import KeyManager
from free_router.quota.breaker import ContextBreaker
from free_router.quota.cooldown import CooldownManager
from free_router.quota.tracker import QuotaTracker

PROVIDER = "google"
MODEL = "gemini-3.5-flash-lite"
EXTERNAL = f"{PROVIDER}/{MODEL}"


class RecordingStore:
    """Minimal in-memory implementation of the telemetry store protocol."""

    def __init__(self) -> None:
        self.observations: list[Observation] = []
        self.aggregates: list[dict[str, Any]] = []
        self.fail_writes = False
        self.prune_calls = 0
        self.pruned = 0
        self.load_rows: list[dict[str, Any]] = []

    async def write_observation(
        self, obs: Observation, aggregate_row: dict[str, Any] | None
    ) -> None:
        if self.fail_writes:
            raise RuntimeError("simulated SQLite failure")
        self.observations.append(obs)
        if aggregate_row is not None:
            self.aggregates.append(aggregate_row)

    async def record_observation(self, obs: Observation) -> None:
        await self.write_observation(obs, None)

    async def upsert_aggregate(self, row: dict[str, Any]) -> None:
        if self.fail_writes:
            raise RuntimeError("simulated SQLite failure")
        self.aggregates.append(row)

    async def load_aggregates(self) -> list[dict[str, Any]]:
        return list(self.load_rows)

    async def prune_observations(self) -> int:
        self.prune_calls += 1
        return self.pruned


class ScriptedAdapter:
    """Returns scripted unary results and streamed chunk sequences."""

    supports_streaming = True

    def __init__(self, results: Sequence[NormalizedResponse | BaseException | list[Any]]) -> None:
        self._results = list(results)

    async def chat_completion(
        self, request: NormalizedRequest, model_id: str, key: Any
    ) -> NormalizedResponse:
        item = self._results.pop(0)
        if isinstance(item, BaseException):
            raise item
        assert isinstance(item, NormalizedResponse)
        return item

    def stream_chat_completion(
        self, request: NormalizedRequest, model_id: str, key: Any
    ) -> AsyncIterator[NormalizedChunk]:
        item = self._results.pop(0)

        async def generate() -> AsyncIterator[NormalizedChunk]:
            if isinstance(item, BaseException):
                raise item
            assert isinstance(item, list)
            for chunk in item:
                yield chunk

        return generate()


def _request(
    *, tools: bool = False, response_format: dict[str, Any] | None = None
) -> NormalizedRequest:
    return NormalizedRequest(
        model=EXTERNAL,
        messages=[{"role": "user", "content": "hello"}],
        tools=[{"type": "function", "function": {"name": "ping"}}] if tools else None,
        response_format=response_format,
    )


def _success(text: str = "hello") -> NormalizedResponse:
    return NormalizedResponse(
        content=text,
        model_used=MODEL,
        finish_reason="stop",
        usage=TokenUsage(input_tokens=5, output_tokens=3),
    )


def _invalid_tool_response() -> NormalizedResponse:
    return NormalizedResponse(
        model_used=MODEL,
        finish_reason="tool_calls",
        tool_calls=[ToolCall(id="call_1", function={"name": "ping", "arguments": "{bad"})],
    )


def _dispatcher(recorder: TelemetryRecorder | None, *, max_attempts: int = 3) -> Dispatcher:
    return Dispatcher(
        key_manager=KeyManager({(PROVIDER, MODEL): {"primary": SecretStr("secret")}}),
        quota=QuotaTracker({(PROVIDER, MODEL): []}),
        cooldown=CooldownManager(durations={(PROVIDER, MODEL): 60.0}),
        breaker=ContextBreaker(),
        http_client=httpx.AsyncClient(),
        max_attempts=max_attempts,
        attempt_budget_seconds=10.0,
        backoff_seconds=0.0,
        telemetry=recorder,
    )


def _recorder(store: RecordingStore) -> TelemetryRecorder:
    return TelemetryRecorder(
        store=store,
        config=TelemetryConfig(),
        prune_interval_seconds=3600.0,
    )


def _use_adapter(monkeypatch: pytest.MonkeyPatch, adapter: ScriptedAdapter) -> None:
    monkeypatch.setattr("free_router.core.dispatch.build_adapter", lambda provider, client: adapter)
    monkeypatch.setattr(
        "free_router.api.stream_dispatch.build_adapter", lambda provider, client: adapter
    )


# --- Unary path ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_unary_retry_then_success_records_one_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()
    _use_adapter(
        monkeypatch,
        ScriptedAdapter([ProviderServerError("boom", http_status=503, retryable=True), _success()]),
    )

    outcome = await _dispatcher(recorder).dispatch(_request(), PROVIDER, MODEL)
    await recorder.close()

    assert outcome.response.content == "hello"
    assert outcome.attempts == 2
    assert len(store.observations) == 1
    observation = store.observations[0]
    assert observation.outcome == Outcome.SUCCESS
    assert observation.actual_tokens == 8


@pytest.mark.asyncio
async def test_unary_all_attempts_fail_records_one_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()
    _use_adapter(
        monkeypatch,
        ScriptedAdapter(
            [
                ProviderServerError("first", http_status=503, retryable=True),
                ProviderServerError("second", http_status=503, retryable=True),
            ]
        ),
    )

    with pytest.raises(ProviderServerError):
        await _dispatcher(recorder, max_attempts=2).dispatch(_request(), PROVIDER, MODEL)
    await recorder.close()

    assert len(store.observations) == 1
    assert store.observations[0].outcome == Outcome.PROVIDER_ERROR
    assert store.observations[0].http_status == 503


@pytest.mark.asyncio
async def test_unary_pre_dispatch_refusal_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()
    _use_adapter(monkeypatch, ScriptedAdapter([]))
    dispatcher = _dispatcher(recorder)
    await dispatcher.cooldown.enter(PROVIDER, MODEL, reason="rate_limited")

    with pytest.raises(ProviderRateLimitError):
        await dispatcher.dispatch(_request(), PROVIDER, MODEL)
    await recorder.close()

    assert store.observations == []


@pytest.mark.asyncio
async def test_unary_client_abort_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()
    _use_adapter(monkeypatch, ScriptedAdapter([asyncio.CancelledError()]))

    with pytest.raises(asyncio.CancelledError):
        await _dispatcher(recorder).dispatch(_request(), PROVIDER, MODEL)
    await recorder.close()

    assert len(store.observations) == 1
    assert store.observations[0].outcome == Outcome.CLIENT_ABORTED


@pytest.mark.asyncio
async def test_unary_invalid_tool_call_is_invalid_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()
    _use_adapter(monkeypatch, ScriptedAdapter([_invalid_tool_response()]))

    await _dispatcher(recorder).dispatch(_request(tools=True), PROVIDER, MODEL)
    await recorder.close()

    observation = store.observations[0]
    assert observation.outcome == Outcome.INVALID_RESPONSE
    assert observation.tool_valid is False


@pytest.mark.asyncio
async def test_unary_empty_completion_is_invalid_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()
    _use_adapter(monkeypatch, ScriptedAdapter([_success(text="")]))

    await _dispatcher(recorder).dispatch(_request(), PROVIDER, MODEL)
    await recorder.close()

    assert store.observations[0].outcome == Outcome.INVALID_RESPONSE


# --- Streaming path -----------------------------------------------------------


def _stream(
    recorder: TelemetryRecorder, *, max_attempts: int = 3
) -> tuple[Any, DispatchConfig, httpx.AsyncClient]:
    return (
        _dispatcher(recorder, max_attempts=max_attempts),
        DispatchConfig(max_attempts=max_attempts, attempt_budget_seconds=10.0, backoff_seconds=0.0),
        httpx.AsyncClient(),
    )


async def _consume(prepared: stream_dispatch.PreparedStream) -> None:
    async for _event in prepared.events:
        pass


@pytest.mark.asyncio
async def test_stream_retry_then_success_records_one_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()
    _use_adapter(
        monkeypatch,
        ScriptedAdapter(
            [
                ProviderServerError("boom", http_status=503, retryable=True),
                [
                    NormalizedChunk(delta="hel"),
                    NormalizedChunk(delta="lo"),
                    NormalizedChunk(finish_reason="stop"),
                ],
            ]
        ),
    )
    dispatcher, policy, client = _stream(recorder)

    prepared = await stream_dispatch.start_stream(
        dispatcher=dispatcher,
        policy=policy,
        http_client=client,
        request=_request(),
        provider=PROVIDER,
        model_id=MODEL,
    )
    await _consume(prepared)
    await recorder.close()

    assert len(store.observations) == 1
    observation = store.observations[0]
    assert observation.outcome == Outcome.SUCCESS
    assert observation.ttfb_ms is not None


@pytest.mark.asyncio
async def test_stream_all_attempts_fail_records_one_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()
    _use_adapter(
        monkeypatch,
        ScriptedAdapter(
            [
                ProviderServerError("first", http_status=503, retryable=True),
                ProviderServerError("second", http_status=503, retryable=True),
            ]
        ),
    )
    dispatcher, policy, client = _stream(recorder, max_attempts=2)

    with pytest.raises(ProviderServerError):
        await stream_dispatch.start_stream(
            dispatcher=dispatcher,
            policy=policy,
            http_client=client,
            request=_request(),
            provider=PROVIDER,
            model_id=MODEL,
        )
    await recorder.close()

    assert len(store.observations) == 1
    assert store.observations[0].outcome == Outcome.PROVIDER_ERROR


@pytest.mark.asyncio
async def test_stream_truncated_without_terminal_event_is_invalid_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()
    _use_adapter(
        monkeypatch,
        ScriptedAdapter([[NormalizedChunk(delta="partial answer")]]),
    )
    dispatcher, policy, client = _stream(recorder)

    prepared = await stream_dispatch.start_stream(
        dispatcher=dispatcher,
        policy=policy,
        http_client=client,
        request=_request(),
        provider=PROVIDER,
        model_id=MODEL,
    )
    await _consume(prepared)
    await recorder.close()

    assert store.observations[0].outcome == Outcome.INVALID_RESPONSE


@pytest.mark.asyncio
async def test_stream_client_abort_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()

    async def aborting() -> AsyncIterator[NormalizedChunk]:
        yield NormalizedChunk(delta="partial")
        raise asyncio.CancelledError()

    class AbortAdapter(ScriptedAdapter):
        def stream_chat_completion(
            self, request: NormalizedRequest, model_id: str, key: Any
        ) -> AsyncIterator[NormalizedChunk]:
            return aborting()

    _use_adapter(monkeypatch, AbortAdapter([]))
    dispatcher, policy, client = _stream(recorder)

    prepared = await stream_dispatch.start_stream(
        dispatcher=dispatcher,
        policy=policy,
        http_client=client,
        request=_request(),
        provider=PROVIDER,
        model_id=MODEL,
    )
    with pytest.raises(asyncio.CancelledError):
        await _consume(prepared)
    await recorder.close()

    assert len(store.observations) == 1
    assert store.observations[0].outcome == Outcome.CLIENT_ABORTED


@pytest.mark.asyncio
async def test_unary_and_streaming_agree_on_invalid_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unary_store = RecordingStore()
    unary = _recorder(unary_store)
    unary.start()
    _use_adapter(monkeypatch, ScriptedAdapter([_invalid_tool_response()]))
    await _dispatcher(unary).dispatch(_request(tools=True), PROVIDER, MODEL)
    await unary.close()

    stream_store = RecordingStore()
    streaming = _recorder(stream_store)
    streaming.start()
    _use_adapter(
        monkeypatch,
        ScriptedAdapter(
            [
                [
                    NormalizedChunk(
                        tool_call_deltas=[
                            stream_dispatch_tool_delta(index=0, id="call_1", name="ping"),
                        ]
                    ),
                    NormalizedChunk(
                        tool_call_deltas=[
                            stream_dispatch_tool_delta(index=0, arguments="{bad"),
                        ]
                    ),
                    NormalizedChunk(finish_reason="tool_calls"),
                ]
            ]
        ),
    )
    dispatcher, policy, client = _stream(streaming)
    prepared = await stream_dispatch.start_stream(
        dispatcher=dispatcher,
        policy=policy,
        http_client=client,
        request=_request(tools=True),
        provider=PROVIDER,
        model_id=MODEL,
    )
    await _consume(prepared)
    await streaming.close()

    assert unary_store.observations[0].outcome == stream_store.observations[0].outcome


def stream_dispatch_tool_delta(
    *, index: int, id: str | None = None, name: str | None = None, arguments: str | None = None
) -> Any:
    from free_router.core.normalization import ToolCallDelta

    function: dict[str, str] = {}
    if name is not None:
        function["name"] = name
    if arguments is not None:
        function["arguments"] = arguments
    return ToolCallDelta(index=index, id=id, function=function or None)


# --- Resilience ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_failing_writer_does_not_change_the_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingStore()
    store.fail_writes = True
    recorder = _recorder(store)
    recorder.start()
    _use_adapter(monkeypatch, ScriptedAdapter([_success()]))
    dispatcher = _dispatcher(recorder)

    outcome = await dispatcher.dispatch(_request(), PROVIDER, MODEL)
    await recorder.close()

    assert outcome.response.content == "hello"
    # The in-memory estimate is authoritative even when persistence is broken.
    estimate = recorder.estimates_for(PROVIDER, MODEL)
    assert estimate is not None
    assert estimate.outcome_samples == 1
    assert estimate.success_rate == 1.0


@pytest.mark.asyncio
async def test_full_queue_drops_without_blocking_and_counts() -> None:
    recorder = TelemetryRecorder(store=RecordingStore(), config=TelemetryConfig())
    recorder._queue = asyncio.Queue(maxsize=1)  # noqa: SLF001
    observation = Observation(provider=PROVIDER, model_id=MODEL, outcome=Outcome.SUCCESS)

    recorder.observe(observation)
    recorder.observe(observation)

    assert recorder.dropped_observations == 1
    assert recorder.estimates_for(PROVIDER, MODEL) is not None


# --- Restore and retention ----------------------------------------------------


@pytest.mark.asyncio
async def test_restore_skips_a_corrupt_row_and_keeps_the_others() -> None:
    store = RecordingStore()
    good = {
        "provider": PROVIDER,
        "model_id": MODEL,
        "success_rate": 0.9,
        "outcome_samples": 10,
        "updated_at": "2026-11-30T12:00:00+00:00",
    }
    store.load_rows = [good, {"provider": PROVIDER, "model_id": "broken", "success_rate": "nope"}]
    recorder = _recorder(store)

    await recorder.restore()

    assert recorder.estimates_for(PROVIDER, MODEL) is not None
    assert recorder.estimates_for(PROVIDER, "broken") is None


@pytest.mark.asyncio
async def test_restore_warning_names_provider_and_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from free_router.core.logging import JsonFormatter

    store = RecordingStore()
    store.load_rows = [{"provider": "google", "model_id": "broken-model", "success_rate": "nope"}]
    recorder = _recorder(store)

    with caplog.at_level("WARNING", logger="free_router.core.telemetry"):
        await recorder.restore()

    skipped = [r for r in caplog.records if r.message == "telemetry_aggregate_row_skipped"]
    assert len(skipped) == 1
    payload = JsonFormatter().format(skipped[0])
    # The operational allowlist is closed; the identifiers must survive it.
    assert '"provider": "google"' in payload
    assert "broken-model" in payload
    assert skipped[0].model == "broken-model"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_persistent_write_fault_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = RecordingStore()
    store.fail_writes = True
    recorder = _recorder(store)
    recorder.start()

    with caplog.at_level("WARNING", logger="free_router.core.telemetry"):
        recorder.observe(Observation(provider=PROVIDER, model_id=MODEL, outcome=Outcome.SUCCESS))
        recorder.observe(Observation(provider=PROVIDER, model_id=MODEL, outcome=Outcome.SUCCESS))
        await recorder.close()

    warnings = [r for r in caplog.records if r.message == "telemetry_write_failed"]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_restore_runs_retention_at_startup() -> None:
    store = RecordingStore()
    store.pruned = 4
    recorder = _recorder(store)

    await recorder.restore()

    assert store.prune_calls == 1


@pytest.mark.asyncio
async def test_observe_failure_does_not_escape() -> None:
    """A defect in the estimator must not reach the caller or the response."""
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()

    def broken_update(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("estimator defect")

    state = EstimateState()
    state.update = broken_update  # type: ignore[method-assign]
    recorder._states[(PROVIDER, MODEL)] = state  # noqa: SLF001

    recorder.observe(Observation(provider=PROVIDER, model_id=MODEL, outcome=Outcome.SUCCESS))
    await recorder.close()

    assert len(store.observations) == 1


@pytest.mark.asyncio
async def test_non_json_response_format_is_not_judged_as_structured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingStore()
    recorder = _recorder(store)
    recorder.start()
    _use_adapter(monkeypatch, ScriptedAdapter([_success(text="plain text answer")]))

    await _dispatcher(recorder).dispatch(
        _request(response_format={"type": "text"}), PROVIDER, MODEL
    )
    await recorder.close()

    observation = store.observations[0]
    assert observation.structured_requested is False
    assert observation.structured_valid is None
    assert observation.outcome == Outcome.SUCCESS


@pytest.mark.asyncio
async def test_telemetry_disabled_records_nothing_and_keeps_the_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_adapter(monkeypatch, ScriptedAdapter([_success()]))
    dispatcher = _dispatcher(None)

    outcome = await dispatcher.dispatch(_request(), PROVIDER, MODEL)

    assert outcome.response.content == "hello"


def test_decay_state_restores_per_metric_timestamps() -> None:
    """A row round-trips each metric's own last-update clock, not one shared value."""
    from datetime import UTC, datetime, timedelta

    state = EstimateState()
    t0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    state.latency_ms = 100.0
    state.latency_updated_at = t0
    state.success_rate = 1.0
    state.outcome_updated_at = t0 + timedelta(minutes=5)
    state.updated_at = t0 + timedelta(minutes=5)

    restored = EstimateState.from_aggregate_row(state.to_aggregate_row(PROVIDER, MODEL))

    assert restored.latency_updated_at == t0
    assert restored.outcome_updated_at == t0 + timedelta(minutes=5)
