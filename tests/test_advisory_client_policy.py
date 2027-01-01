"""Hermetic unit tests for per-client disable policy (T141)."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from free_router.advisory import (
    UNIDENTIFIED_CLIENT_ID,
    AdvisoryInputPipeline,
    AdvisorySkipReason,
    AdvisoryUtilityResource,
    DecisionQuestion,
    DecisionRequest,
    DecisionResponse,
    QuestionAnswer,
    check_client_policy,
    resolve_client_id,
)
from free_router.core.config import AdvisoryConfig, QuestionDefinition, QuestionSet
from free_router.quota.dimensions import DimensionResource, Provenance, QuotaDimension, WindowReset


class _NeverCallClient:
    def __init__(self) -> None:
        self.calls = 0

    async def evaluate(self, request: DecisionRequest, api_key: SecretStr) -> DecisionResponse:
        self.calls += 1
        return DecisionResponse(
            model_version=request.model,
            answers=(
                QuestionAnswer(
                    question_id="task_type",
                    option_probabilities={"coding": 1.0, "other": 0.0},
                    confidence=1.0,
                ),
            ),
        )


def _config(*, mode: str, disabled_clients: list[str]) -> AdvisoryConfig:
    q = DecisionQuestion(id="task_type", prompt="Classify.", options=("coding", "other"))
    return AdvisoryConfig(
        provider="google",
        model="gemini-decision-2",
        mode=mode,  # type: ignore[arg-type]
        quota=[
            QuotaDimension(
                resource=DimensionResource.REQUESTS,
                limit=10.0,
                window_seconds=60.0,
                reset=WindowReset.ROLLING,
                provenance=Provenance.PUBLISHED,
            )
        ],
        question_set=QuestionSet(
            version="v1-custom",
            questions=[QuestionDefinition(id=q.id, prompt=q.prompt, options=list(q.options))],
        ),
        disabled_clients=disabled_clients,
    )


def test_exact_case_sensitive_matching() -> None:
    allowed = check_client_policy("OpenHands", ["openhands"])
    assert allowed.client_id == "OpenHands"
    assert allowed.disabled is False
    assert allowed.skip_reason is None

    blocked = check_client_policy("openhands", ["openhands"])
    assert blocked.client_id == "openhands"
    assert blocked.disabled is True
    assert blocked.skip_reason is AdvisorySkipReason.CLIENT_DISABLED


@pytest.mark.parametrize(
    "raw_header",
    [
        None,
        "",
        "   ",
        " openhands",
        "openhands ",
        "openhands\n",
        "my agent",
        "agent/1",
        "agent<script>",
        "agént",
        "a" * 129,
    ],
)
def test_absent_empty_or_malformed_headers_map_to_unidentified(raw_header: str | None) -> None:
    assert resolve_client_id(raw_header) == UNIDENTIFIED_CLIENT_ID
    blocked = check_client_policy(raw_header, [UNIDENTIFIED_CLIENT_ID])
    assert blocked.client_id == UNIDENTIFIED_CLIENT_ID
    assert blocked.disabled is True
    assert blocked.skip_reason is AdvisorySkipReason.CLIENT_DISABLED


@pytest.mark.parametrize("mode", ["shadow", "active"])
async def test_disabled_client_skips_before_extraction_cache_or_call_in_both_modes(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(mode=mode, disabled_clients=["openhands", UNIDENTIFIED_CLIENT_ID])
    client = _NeverCallClient()
    resource = AdvisoryUtilityResource(
        config=cfg,
        credentials={"primary": SecretStr("sk-advisory-sentinel")},
        client=client,
    )
    pipeline = AdvisoryInputPipeline(config=cfg, resource=resource)

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("Extraction must not run for a disabled client.")

    monkeypatch.setattr("free_router.advisory.pipeline.extract_minimized_input", _boom)

    res_named = await pipeline.evaluate(
        messages=[{"role": "user", "content": "hello"}],
        raw_client_id="openhands",
    )
    assert res_named.ok is False
    assert res_named.mode == mode
    assert res_named.client_id == "openhands"
    assert res_named.skip_reason is AdvisorySkipReason.CLIENT_DISABLED

    res_malformed = await pipeline.evaluate(
        messages=[{"role": "user", "content": "hello"}],
        raw_client_id="bad\nheader<SENTINEL>",
    )
    assert res_malformed.ok is False
    assert res_malformed.mode == mode
    assert res_malformed.client_id == UNIDENTIFIED_CLIENT_ID
    assert res_malformed.skip_reason is AdvisorySkipReason.CLIENT_DISABLED
    assert "SENTINEL" not in str(res_malformed.model_dump())

    assert client.calls == 0
    assert len(pipeline.cache) == 0


async def test_disabled_client_does_not_read_prepopulated_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(mode="active", disabled_clients=["openhands"])
    client = _NeverCallClient()
    resource = AdvisoryUtilityResource(
        config=cfg,
        credentials={"primary": SecretStr("sk-advisory-sentinel")},
        client=client,
    )
    pipeline = AdvisoryInputPipeline(config=cfg, resource=resource)

    # Pre-populate the cache via an allowed client for the same excerpt.
    allowed = await pipeline.evaluate(
        messages=[{"role": "user", "content": "hello"}],
        raw_client_id="other-agent",
    )
    assert allowed.ok is True
    assert len(pipeline.cache) == 1
    assert client.calls == 1

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("Disabled client must not reach extraction or cache.")

    monkeypatch.setattr(pipeline.cache, "get", _boom)
    monkeypatch.setattr("free_router.advisory.pipeline.extract_minimized_input", _boom)

    blocked = await pipeline.evaluate(
        messages=[{"role": "user", "content": "hello"}],
        raw_client_id="openhands",
    )
    assert blocked.ok is False
    assert blocked.cache_hit is False
    assert blocked.skip_reason is AdvisorySkipReason.CLIENT_DISABLED
    assert client.calls == 1
