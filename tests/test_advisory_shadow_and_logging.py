"""Tests for shadow mode, single-candidate/explicit no-call, and content-free logs."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from conftest import LogRecorder, capabilities_yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from free_router.advisory.pipeline import PreparedAdvisoryResult
from free_router.advisory.scoring import AdvisoryDecisionRecord
from free_router.advisory.types import AdvisorySkipReason, QuestionAnswer
from free_router.core.capabilities import RequestRequirements
from free_router.core.config import (
    AdvisoryConfig,
    Capabilities,
    CapabilityValue,
    Config,
    ModelConfig,
    QuestionDefinition,
    QuestionSet,
    RoutingConfig,
    RoutingPrior,
    RoutingWeights,
)
from free_router.core.logging import JsonFormatter
from free_router.core.routing import async_resolve_request, resolve_request
from free_router.providers.google.adapter import GOOGLE_API_BASE
from free_router.quota.dimensions import DimensionResource, Provenance, QuotaDimension, WindowReset


class _StubPipeline:
    def __init__(self, config: AdvisoryConfig, result: PreparedAdvisoryResult) -> None:
        self._config = config
        self._result = result
        self.calls = 0

    @property
    def config(self) -> AdvisoryConfig:
        return self._config

    async def evaluate(
        self, *, messages: object, raw_client_id: str | None
    ) -> PreparedAdvisoryResult:
        self.calls += 1
        return self._result


def _model(model_id: str, *, quality: int, cost: float | None) -> ModelConfig:
    return ModelConfig(
        id=model_id,
        provider="google",
        provider_id=model_id,
        quota=[
            QuotaDimension(
                resource=DimensionResource.REQUESTS,
                limit=100,
                window_seconds=60,
                reset=WindowReset.ROLLING,
                provenance=Provenance.PUBLISHED,
            )
        ],
        capabilities=Capabilities(
            context_window=CapabilityValue[int](value=128000, provenance="published", source="doc"),
            supports_streaming=CapabilityValue[bool](
                value=True, provenance="published", source="doc"
            ),
            supports_tools=CapabilityValue[bool](value=True, provenance="published", source="doc"),
            supports_vision=CapabilityValue[bool](
                value=False, provenance="published", source="doc"
            ),
            supports_json_schema=CapabilityValue[bool](
                value=True, provenance="published", source="doc"
            ),
        ),
        routing=RoutingPrior(quality=quality, latency_ms=500, cost=cost),
    )


def _config(
    *,
    mode: str = "shadow",
    single_model: bool = False,
    selection_policy: str = "cheapest_adequate",
    max_weight_adjustment: float = 0.5,
    cheap_cost: float | None = 0.1,
) -> Config:
    models = [_model("strong-neon", quality=95, cost=10.0)]
    if not single_model:
        models.append(_model("cheap-ember", quality=60, cost=cheap_cost))
    advisory = AdvisoryConfig(
        provider="google",
        model="gemini-decision-2",
        mode=mode,  # type: ignore[arg-type]
        selection_policy=selection_policy,  # type: ignore[arg-type]
        quota=[
            QuotaDimension(
                resource=DimensionResource.REQUESTS,
                limit=200,
                window_seconds=60,
                reset=WindowReset.ROLLING,
                provenance=Provenance.PUBLISHED,
            )
        ],
        question_set=QuestionSet(
            version="v1",
            questions=[
                QuestionDefinition(
                    id="task_type",
                    prompt="Classify task.",
                    options=[
                        "coding",
                        "agentic_tool_use",
                        "chat_summarization",
                        "extraction",
                        "other",
                    ],
                ),
                QuestionDefinition(
                    id="difficulty",
                    prompt="Rate difficulty.",
                    options=["1", "2", "3", "4", "5"],
                ),
                QuestionDefinition(
                    id="deep_reasoning_needed",
                    prompt="Deep reasoning?",
                    options=["no", "yes"],
                ),
            ],
        ),
        max_weight_adjustment=max_weight_adjustment,
    )
    return Config(
        models=models,
        routing=RoutingConfig(
            weights=RoutingWeights(quality=0.5, tool_support=0.0, latency=0.0, cost=0.5),
            latency_ceiling_ms=5000,
        ),
        advisory=advisory,
    )


def _simple_result(mode: str) -> PreparedAdvisoryResult:
    return PreparedAdvisoryResult(
        ok=True,
        mode=mode,  # type: ignore[arg-type]
        client_id="openhands",
        cache_hit=False,
        model_used="gemini-decision-2",
        latency_ms=12.5,
        answers=(
            QuestionAnswer(
                question_id="difficulty",
                option_probabilities={"1": 1.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 0.0},
                confidence=1.0,
            ),
            QuestionAnswer(
                question_id="deep_reasoning_needed",
                option_probabilities={"no": 1.0, "yes": 0.0},
                confidence=1.0,
            ),
            QuestionAnswer(
                question_id="task_type",
                option_probabilities={
                    "coding": 0.0,
                    "agentic_tool_use": 0.0,
                    "chat_summarization": 1.0,
                    "extraction": 0.0,
                    "other": 0.0,
                },
                confidence=1.0,
            ),
        ),
    )


@pytest.mark.asyncio
async def test_shadow_mode_keeps_baseline_selection_and_logs_hypothetical() -> None:
    cfg = _config(mode="shadow")
    assert cfg.advisory is not None
    pipeline = _StubPipeline(cfg.advisory, _simple_result("shadow"))

    target, decision = await async_resolve_request(
        cfg,
        RequestRequirements(
            requires_tools=False,
            requires_vision=False,
            requires_json_schema=False,
            requires_streaming=False,
            input_tokens=100,
            reserved_output=0,
        ),
        "free",
        advisory_pipeline=pipeline,  # type: ignore[arg-type]
        messages=[{"role": "user", "content": "SECRET_SENTINEL_EXCERPT"}],
        raw_client_id="openhands",
    )
    assert pipeline.calls == 1
    assert decision is not None
    assert target.model.id == "strong-neon"
    assert decision.selected == "strong-neon"
    assert decision.advisory is not None
    assert decision.advisory.mode == "shadow"
    assert decision.advisory.status == "shadowed"
    assert decision.advisory.signals_applied is False
    assert decision.advisory.baseline_selected == "strong-neon"
    assert decision.advisory.hypothetical_selected == "cheap-ember"
    assert decision.advisory.selected == "strong-neon"
    assert "SECRET_SENTINEL_EXCERPT" not in json.dumps(decision.model_dump())


@pytest.mark.asyncio
async def test_active_mode_applies_adjusted_selection() -> None:
    cfg = _config(mode="active")
    assert cfg.advisory is not None
    pipeline = _StubPipeline(cfg.advisory, _simple_result("active"))

    target, decision = await async_resolve_request(
        cfg,
        RequestRequirements(
            requires_tools=False,
            requires_vision=False,
            requires_json_schema=False,
            requires_streaming=False,
            input_tokens=100,
            reserved_output=0,
        ),
        "free",
        advisory_pipeline=pipeline,  # type: ignore[arg-type]
        messages=[{"role": "user", "content": "hello"}],
        raw_client_id="openhands",
    )
    assert pipeline.calls == 1
    assert decision is not None
    assert target.model.id == "cheap-ember"
    assert decision.selected == "cheap-ember"
    assert decision.advisory is not None
    assert decision.advisory.status == "evaluated"
    assert decision.advisory.signals_applied is True


@pytest.mark.asyncio
async def test_single_candidate_and_explicit_model_do_not_call_advisory() -> None:
    single_cfg = _config(mode="active", single_model=True)
    assert single_cfg.advisory is not None
    pipeline = _StubPipeline(single_cfg.advisory, _simple_result("active"))

    _, decision = await async_resolve_request(
        single_cfg,
        RequestRequirements(
            requires_tools=False,
            requires_vision=False,
            requires_json_schema=False,
            requires_streaming=False,
            input_tokens=100,
            reserved_output=0,
        ),
        "free",
        advisory_pipeline=pipeline,  # type: ignore[arg-type]
        messages=[{"role": "user", "content": "hello"}],
    )
    assert pipeline.calls == 0
    assert decision is not None
    assert decision.advisory is not None
    assert decision.advisory.status == "skipped"
    assert decision.advisory.skip_reason == AdvisorySkipReason.SINGLE_CANDIDATE.value

    multi_cfg = _config(mode="active", single_model=False)
    assert multi_cfg.advisory is not None
    pipeline2 = _StubPipeline(multi_cfg.advisory, _simple_result("active"))
    target, explicit_decision = await async_resolve_request(
        multi_cfg,
        RequestRequirements(
            requires_tools=False,
            requires_vision=False,
            requires_json_schema=False,
            requires_streaming=False,
            input_tokens=100,
            reserved_output=0,
        ),
        "strong-neon",
        advisory_pipeline=pipeline2,  # type: ignore[arg-type]
        messages=[{"role": "user", "content": "hello"}],
    )
    assert pipeline2.calls == 0
    assert target.model.id == "strong-neon"
    assert explicit_decision is None


def test_json_formatter_emits_advisory_allowlist_field() -> None:
    record = AdvisoryDecisionRecord(
        mode="shadow",
        status="skipped",
        skip_reason="single_candidate",
        question_set_version="v1",
        baseline_selected="m1",
        hypothetical_selected="m1",
        selected="m1",
        selection_policy="cheapest_adequate",
    )
    log_record = logging.LogRecord(
        name="free_router.api.routes",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="routing_decision",
        args=(),
        exc_info=None,
    )
    log_record.advisory = record.model_dump()
    formatted = json.loads(JsonFormatter().format(log_record))
    assert formatted["advisory"]["skip_reason"] == "single_candidate"


def _requirements() -> RequestRequirements:
    return RequestRequirements(
        requires_tools=False,
        requires_vision=False,
        requires_json_schema=False,
        requires_streaming=False,
        input_tokens=100,
        reserved_output=0,
    )


@pytest.mark.asyncio
async def test_skipped_pipeline_result_matches_sync_baseline_exactly() -> None:
    """A skipped advisory stage must be indistinguishable from sync baseline (T143)."""
    cfg = _config(mode="active")
    assert cfg.advisory is not None
    skipped = PreparedAdvisoryResult(
        ok=False,
        mode="active",
        client_id="openhands",
        skip_reason=AdvisorySkipReason.CLIENT_DISABLED,
    )
    pipeline = _StubPipeline(cfg.advisory, skipped)

    _, async_decision = await async_resolve_request(
        cfg,
        _requirements(),
        "free",
        advisory_pipeline=pipeline,  # type: ignore[arg-type]
        messages=[{"role": "user", "content": "hello"}],
        raw_client_id="openhands",
    )
    _, sync_decision = resolve_request(cfg, _requirements(), "free")
    assert async_decision is not None
    assert sync_decision is not None
    assert async_decision.selected == sync_decision.selected
    assert async_decision.score == sync_decision.score
    assert async_decision.weights == sync_decision.weights
    assert async_decision.candidates == sync_decision.candidates
    assert async_decision.excluded == sync_decision.excluded
    assert async_decision.advisory is not None
    assert async_decision.advisory.status == "skipped"
    assert async_decision.advisory.skip_reason == AdvisorySkipReason.CLIENT_DISABLED
    assert async_decision.advisory.signals_applied is False


@pytest.mark.asyncio
async def test_scoring_failure_degrades_to_baseline_and_never_raises() -> None:
    """Invalid cost metadata at scoring time must not fail the user request (spec §11)."""
    cfg = _config(mode="active", cheap_cost=None)
    assert cfg.advisory is not None
    pipeline = _StubPipeline(cfg.advisory, _simple_result("active"))

    target, decision = await async_resolve_request(
        cfg,
        _requirements(),
        "free",
        advisory_pipeline=pipeline,  # type: ignore[arg-type]
        messages=[{"role": "user", "content": "hello"}],
        raw_client_id="openhands",
    )
    assert target.model.id == "strong-neon"
    assert decision is not None
    assert decision.advisory is not None
    assert decision.advisory.status == "skipped"
    assert decision.advisory.skip_reason == AdvisorySkipReason.INVALID_RESPONSE
    assert decision.advisory.signals_applied is False
    assert decision.advisory.questions  # signals were received and recorded


@pytest.mark.asyncio
async def test_quality_first_reports_zero_effective_cost_weight() -> None:
    """Under quality_first the decision weights must show cost treated as zero."""
    cfg = _config(mode="active", selection_policy="quality_first")
    assert cfg.advisory is not None
    pipeline = _StubPipeline(cfg.advisory, _simple_result("active"))

    _, decision = await async_resolve_request(
        cfg,
        _requirements(),
        "free",
        advisory_pipeline=pipeline,  # type: ignore[arg-type]
        messages=[{"role": "user", "content": "hello"}],
        raw_client_id="openhands",
    )
    assert decision is not None
    assert decision.weights.cost == 0.0
    assert decision.advisory is not None
    assert decision.advisory.adjusted_weights is not None
    assert decision.advisory.adjusted_weights.cost == 0.0
    # Declared priors are still recorded per candidate (spec §10).
    assert {a.model: a.cost_prior for a in decision.advisory.score_adjustments} == {
        "strong-neon": 10.0,
        "cheap-ember": 0.1,
    }


@pytest.mark.asyncio
async def test_in_flight_snapshot_isolated_from_mutation_during_advisory_await() -> None:
    """Candidates captured before the await decide the outcome (T143)."""
    cfg = _config(mode="active")
    assert cfg.advisory is not None

    class _MutatingPipeline(_StubPipeline):
        async def evaluate(
            self, *, messages: object, raw_client_id: str | None
        ) -> PreparedAdvisoryResult:
            self.calls += 1
            cfg.models.clear()
            return self._result

    pipeline = _MutatingPipeline(cfg.advisory, _simple_result("active"))
    target, decision = await async_resolve_request(
        cfg,
        _requirements(),
        "free",
        advisory_pipeline=pipeline,  # type: ignore[arg-type]
        messages=[{"role": "user", "content": "hello"}],
        raw_client_id="openhands",
    )
    assert pipeline.calls == 1
    assert target.model.id == "cheap-ember"
    assert decision is not None
    assert decision.selected == "cheap-ember"


def test_advisory_record_rejects_unsafe_skip_reason_and_fallback_trigger() -> None:
    """The record schema is closed over the safe taxonomy (T147)."""
    with pytest.raises(ValidationError):
        AdvisoryDecisionRecord(
            mode="shadow",
            status="skipped",
            skip_reason="bogus_reason_with_raw_text",
            question_set_version="v1",
            baseline_selected="m1",
            selected="m1",
            selection_policy="cheapest_adequate",
        )
    with pytest.raises(ValidationError):
        AdvisoryDecisionRecord(
            mode="shadow",
            status="skipped",
            fallback_trigger="raw provider error text",
            question_set_version="v1",
            baseline_selected="m1",
            selected="m1",
            selection_policy="cheapest_adequate",
        )


# ---------------------------------------------------------------------------
# Route-level end-to-end tests through a fake transport (T147/T148)
# ---------------------------------------------------------------------------

_DECISIONS_URL = f"{GOOGLE_API_BASE}/v1beta/decisions"
_CHAT_URL = f"{GOOGLE_API_BASE}/v1beta/models/gemini-3.5-flash-lite:generateContent"
_CHAT_PRO_URL = f"{GOOGLE_API_BASE}/v1beta/models/gemini-3.5-pro:generateContent"
_STREAM_URL = f"{GOOGLE_API_BASE}/v1beta/models/gemini-3.5-flash-lite:streamGenerateContent?alt=sse"
_GEMINI_RESP = {
    "candidates": [
        {
            "content": {"parts": [{"text": "response from gemini"}], "role": "model"},
            "finishReason": "STOP",
            "index": 0,
        }
    ]
}
_STREAM_BODY = (
    b'data: {"candidates":[{"content":{"parts":[{"text":"chunk"}]},"finishReason":"STOP"}]}\n\n'
)


def _decision_body() -> dict[str, Any]:
    return {
        "model": "gemini-decision-2",
        "answers": {
            "difficulty": {
                "type": "choice",
                "choice": "1",
                "probabilities": {"1": 1.0, "2": 0.0, "3": 0.0, "4": 0.0, "5": 0.0},
                "confidence": 1.0,
            },
            "deep_reasoning_needed": {
                "type": "choice",
                "choice": "no",
                "probabilities": {"no": 1.0, "yes": 0.0},
                "confidence": 1.0,
            },
            "task_type": {
                "type": "choice",
                "choice": "chat_summarization",
                "probabilities": {
                    "coding": 0.0,
                    "agentic_tool_use": 0.0,
                    "chat_summarization": 1.0,
                    "extraction": 0.0,
                    "other": 0.0,
                },
                "confidence": 1.0,
            },
        },
        "usage": {"total_input_tokens": 42},
    }


def _advisory_yaml() -> str:
    def model_yaml(model_id: str, provider_id: str, quality: int, cost: float) -> str:
        return (
            f'  - id: "{model_id}"\n'
            f'    provider: "google"\n'
            f'    provider_id: "{provider_id}"\n'
            "    routing:\n"
            f"      quality: {quality}\n"
            "      latency_ms: 500\n"
            f"      cost: {cost}\n" + capabilities_yaml()
        )

    return (
        "routing:\n"
        "  weights:\n"
        "    quality: 0.5\n"
        "    tool_support: 0.0\n"
        "    latency: 0.0\n"
        "    cost: 0.5\n"
        "  latency_ceiling_ms: 5000\n"
        "advisory:\n"
        '  provider: "google"\n'
        '  model: "gemini-decision-2"\n'
        '  mode: "active"\n'
        "  quota:\n"
        '    - resource: "requests"\n'
        "      limit: 200\n"
        "      window_seconds: 60\n"
        '      reset: "rolling"\n'
        '      provenance: "published"\n'
        '    - resource: "tokens"\n'
        "      limit: 50000\n"
        "      window_seconds: 60\n"
        '      reset: "rolling"\n'
        '      provenance: "published"\n'
        "  question_set:\n"
        '    version: "v1"\n'
        "    questions:\n"
        '      - id: "difficulty"\n'
        '        prompt: "Rate difficulty 1-5."\n'
        '        options: ["1", "2", "3", "4", "5"]\n'
        '      - id: "deep_reasoning_needed"\n'
        '        prompt: "Is deep reasoning needed?"\n'
        '        options: ["no", "yes"]\n'
        '      - id: "task_type"\n'
        '        prompt: "Classify the task."\n'
        '        options: ["coding", "agentic_tool_use", "chat_summarization",'
        ' "extraction", "other"]\n'
        "  max_weight_adjustment: 0.5\n"
        "models:\n"
        + model_yaml("google/gemini-3.5-pro", "gemini-3.5-pro", 95, 10.0)
        + model_yaml("google/gemini-3.5-flash-lite", "gemini-3.5-flash-lite", 60, 0.1)
    )


def _advisory_app(write_config: Any, set_api_key: Any, tmp_path: Path, monkeypatch: Any) -> Any:
    from free_router.api.main import create_app

    set_api_key()
    monkeypatch.setenv("ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY", "ADV-KEY-SENTINEL-777")
    monkeypatch.setenv("ROUTER_DB_PATH", str(tmp_path / "router.db"))
    write_config(_advisory_yaml())
    return create_app()


@respx.mock
def test_route_unary_and_streaming_apply_advisory_with_content_free_logs(
    write_config: Any, set_api_key: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Active advisory applies once per user turn on unary and streaming (T147/T148)."""
    from free_router.api.main import _publish_snapshot

    decisions = respx.post(_DECISIONS_URL).mock(
        return_value=httpx.Response(200, json=_decision_body())
    )
    respx.post(_CHAT_URL).mock(return_value=httpx.Response(200, json=_GEMINI_RESP))
    respx.post(_STREAM_URL).mock(
        return_value=httpx.Response(
            200, content=_STREAM_BODY, headers={"Content-Type": "text/event-stream"}
        )
    )
    app = _advisory_app(write_config, set_api_key, tmp_path, monkeypatch)

    recorder = LogRecorder()
    root = logging.getLogger()
    try:
        with TestClient(app) as test_client:
            pipeline_before = app.state.advisory_pipeline
            assert pipeline_before is not None
            root.addHandler(recorder.handler)
            root.setLevel(logging.INFO)
            body = {
                "model": "free",
                "messages": [{"role": "user", "content": "SECRET_SENTINEL_EXCERPT"}],
            }
            unary = test_client.post("/v1/chat/completions", json=body)
            assert unary.status_code == 200
            assert unary.json()["model"] == "google/gemini-3.5-flash-lite"

            # An admin snapshot publication must not reset advisory state (T148).
            _publish_snapshot(app, app.state.runtime_snapshot)
            assert app.state.advisory_pipeline is pipeline_before

            streamed = test_client.post("/v1/chat/completions", json={**body, "stream": True})
            assert streamed.status_code == 200
            assert "google/gemini-3.5-flash-lite" in streamed.text
            # Same user turn: cache hit, no second decision-model call.
            assert decisions.call_count == 1
    finally:
        root.removeHandler(recorder.handler)
        recorder.close()

    routing_records = [r for r in recorder.records if r.get("event") == "routing_decision"]
    assert len(routing_records) == 2
    first, second = routing_records
    assert first["selected"] == "google/gemini-3.5-flash-lite"
    assert first["advisory"]["status"] == "evaluated"
    assert first["advisory"]["signals_applied"] is True
    assert first["advisory"]["hypothetical_selected"] == "google/gemini-3.5-flash-lite"
    assert first["advisory"]["cache_hit"] is False
    assert second["advisory"]["cache_hit"] is True
    assert second["selected"] == first["selected"]
    serialised = json.dumps(routing_records)
    assert "SECRET_SENTINEL_EXCERPT" not in serialised
    assert "ADV-KEY-SENTINEL-777" not in serialised


@respx.mock
def test_route_decision_provider_failure_degrades_to_baseline_without_retry(
    write_config: Any, set_api_key: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider error skips the stage once, routes baseline, leaks nothing (T148)."""
    decisions = respx.post(_DECISIONS_URL).mock(
        return_value=httpx.Response(500, text="RAW_PROVIDER_SENTINEL")
    )
    respx.post(_CHAT_PRO_URL).mock(return_value=httpx.Response(200, json=_GEMINI_RESP))
    app = _advisory_app(write_config, set_api_key, tmp_path, monkeypatch)

    recorder = LogRecorder()
    root = logging.getLogger()
    try:
        with TestClient(app) as test_client:
            root.addHandler(recorder.handler)
            root.setLevel(logging.INFO)
            response = test_client.post(
                "/v1/chat/completions",
                json={
                    "model": "free",
                    "messages": [{"role": "user", "content": "SECRET_SENTINEL_EXCERPT"}],
                },
            )
    finally:
        root.removeHandler(recorder.handler)
        recorder.close()

    # Baseline (quality-only) selection wins when the stage is skipped.
    assert response.status_code == 200
    assert response.json()["model"] == "google/gemini-3.5-pro"
    # Exactly one decision call: no retry beyond the (non-quota) failure.
    assert decisions.call_count == 1
    routing_records = [r for r in recorder.records if r.get("event") == "routing_decision"]
    assert len(routing_records) == 1
    record = routing_records[0]
    assert record["selected"] == "google/gemini-3.5-pro"
    assert record["advisory"]["status"] == "skipped"
    assert record["advisory"]["skip_reason"] == "provider_error"
    serialised = json.dumps(record)
    assert "SECRET_SENTINEL_EXCERPT" not in serialised
    assert "RAW_PROVIDER_SENTINEL" not in serialised
    assert "ADV-KEY-SENTINEL-777" not in serialised
