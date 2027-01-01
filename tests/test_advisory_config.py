"""Unit tests for M8 advisory config schema, cost metadata, and credentials."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from free_router.core.config import (
    AdvisoryConfig,
    ConfigError,
    QuestionDefinition,
    QuestionSet,
    RoutingPrior,
    RoutingWeights,
    advisory_key_env_var,
    load_config,
)


def _v1_questions() -> list[dict[str, Any]]:
    return [
        {
            "id": "task_type",
            "prompt": "Classify the task type.",
            "options": [
                "coding",
                "agentic_tool_use",
                "chat_summarization",
                "extraction",
                "other",
            ],
        },
        {
            "id": "difficulty",
            "prompt": "Rate difficulty from 1 to 5.",
            "options": ["1", "2", "3", "4", "5"],
        },
        {
            "id": "deep_reasoning_needed",
            "prompt": "Is deep reasoning needed?",
            "options": ["no", "yes"],
        },
    ]


def _published_quota() -> list[dict[str, Any]]:
    return [
        {
            "resource": "requests",
            "limit": 200,
            "window_seconds": 60,
            "reset": "rolling",
            "provenance": "published",
        },
        {
            "resource": "tokens",
            "limit": 50000,
            "window_seconds": 60,
            "reset": "rolling",
            "provenance": "published",
        },
    ]


def _base_yaml(
    *,
    routing: dict[str, Any] | None = None,
    advisory: dict[str, Any] | None = None,
    model_cost: float | None = 1.0,
    model_provider_id: str = "gemini-3.5-flash-lite",
) -> dict[str, Any]:
    routing_prior: dict[str, Any] = {"quality": 75, "latency_ms": 1200}
    if model_cost is not None:
        routing_prior["cost"] = model_cost
    doc: dict[str, Any] = {
        "models": [
            {
                "id": f"google/{model_provider_id}",
                "provider": "google",
                "provider_id": model_provider_id,
                "capabilities": {
                    "context_window": {
                        "value": 100000,
                        "provenance": "published",
                        "source": "docs 2026",
                    },
                    "supports_streaming": {"value": True, "provenance": "assumed"},
                    "supports_tools": {"value": True, "provenance": "assumed"},
                    "supports_vision": {"value": False, "provenance": "assumed"},
                    "supports_json_schema": {"value": True, "provenance": "assumed"},
                },
                "routing": routing_prior,
            }
        ]
    }
    if routing is not None:
        doc["routing"] = routing
    if advisory is not None:
        doc["advisory"] = advisory
    return doc


def _write_yaml(tmp_path: Path, doc: dict[str, Any]) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


def _valid_advisory(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "provider": "google",
        "model": "gemini-decision-2",
        "quota": _published_quota(),
        "question_set": {"version": "v1", "questions": _v1_questions()},
    }
    data.update(overrides)
    return data


def test_advisory_absent_needs_no_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "chat-key-sentinel")
    monkeypatch.delenv("ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY", raising=False)
    path = _write_yaml(tmp_path, _base_yaml(model_cost=None))
    cfg = load_config(path, resolve_keys=True)
    assert cfg.advisory is None
    assert cfg.resolve_advisory_key_material() == {}


def test_advisory_env_var_derivation() -> None:
    assert advisory_key_env_var("google", "primary") == "ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY"
    assert advisory_key_env_var("google", "secondary") == "ROUTER_ADVISORY_GOOGLE_KEY_SECONDARY"


def test_advisory_rejects_unknown_keys() -> None:
    with pytest.raises(ValidationError):
        AdvisoryConfig.model_validate(_valid_advisory(unexpected=True))


def test_advisory_fallback_pairing_enforced() -> None:
    with pytest.raises(ValidationError, match="configured together"):
        AdvisoryConfig.model_validate(_valid_advisory(fallback_model="gemini-decision-1"))

    with pytest.raises(ValidationError, match="configured together"):
        AdvisoryConfig.model_validate(_valid_advisory(fallback_quota=_published_quota()))

    cfg = AdvisoryConfig.model_validate(
        _valid_advisory(
            fallback_model="gemini-decision-1",
            fallback_quota=_published_quota(),
        )
    )
    assert cfg.fallback_model == "gemini-decision-1"


def test_advisory_rejects_placeholder_quota() -> None:
    bad_quota = [
        {
            "resource": "requests",
            "limit": 200,
            "window_seconds": 60,
            "reset": "rolling",
            "provenance": "placeholder",
        }
    ]
    with pytest.raises(ValidationError, match="placeholder"):
        AdvisoryConfig.model_validate(_valid_advisory(quota=bad_quota))


def test_advisory_rejects_over_cap_aliases() -> None:
    with pytest.raises(ValidationError, match="at most 2"):
        AdvisoryConfig.model_validate(
            _valid_advisory(key_aliases=["primary", "secondary", "third"])
        )


def test_question_set_v1_and_non_v1_validation() -> None:
    # Missing canonical question fails for v1
    with pytest.raises(ValidationError, match="requires canonical question"):
        QuestionSet(
            version="v1",
            questions=[QuestionDefinition.model_validate(q) for q in _v1_questions()[:2]],
        )

    # Extra question allowed in v1
    extra = _v1_questions() + [
        {"id": "extra_note", "prompt": "Extra?", "options": ["a", "b"]},
    ]
    qs = QuestionSet(
        version="v1",
        questions=[QuestionDefinition.model_validate(q) for q in extra],
    )
    assert len(qs.questions) == 4

    # Non-v1 labels are allowed in Batch 1
    custom = QuestionSet(
        version="v2-draft",
        questions=[QuestionDefinition(id="custom_q", prompt="Pick one.", options=["x", "y"])],
    )
    assert custom.version == "v2-draft"


def test_provider_contract_bounds_and_alias_shape() -> None:
    for options in (
        ["only"],
        [f"opt{i}" for i in range(256)],
        ["ok", " leading"],
        ["ok", "trailing "],
        ["ok", "bad\x00char"],
        ["ok", "bad nbsp"],
        ["ok", "x" * 129],
    ):
        with pytest.raises(ValidationError):
            QuestionDefinition(id="q", prompt="Pick.", options=options)
    with pytest.raises(ValidationError):
        QuestionSet(
            version="v2",
            questions=[
                QuestionDefinition(id=f"q{i}", prompt="Pick.", options=["a", "b"])
                for i in range(1001)
            ],
        )
    with pytest.raises(ValidationError, match="must start with a letter"):
        AdvisoryConfig.model_validate(_valid_advisory(key_aliases=["1bad"]))


def test_cheapest_adequate_requires_routing_and_cost(tmp_path: Path) -> None:
    # Missing routing block fails closed
    p1 = _write_yaml(tmp_path, _base_yaml(routing=None, advisory=_valid_advisory()))
    with pytest.raises(ConfigError, match="requires a 'routing' block"):
        load_config(p1, resolve_keys=False)

    # Missing weights.cost fails closed
    p2 = _write_yaml(
        tmp_path,
        _base_yaml(
            routing={"weights": {"quality": 0.6, "tool_support": 0.3, "latency": 0.1}},
            advisory=_valid_advisory(),
        ),
    )
    with pytest.raises(ConfigError, match="weights.cost"):
        load_config(p2, resolve_keys=False)

    # Missing model routing.cost fails closed
    p3 = _write_yaml(
        tmp_path,
        _base_yaml(
            routing={"weights": {"quality": 0.5, "tool_support": 0.2, "latency": 0.1, "cost": 0.2}},
            model_cost=None,
            advisory=_valid_advisory(),
        ),
    )
    with pytest.raises(ConfigError, match="routing.cost"):
        load_config(p3, resolve_keys=False)

    # Valid cheapest_adequate config succeeds
    p4 = _write_yaml(
        tmp_path,
        _base_yaml(
            routing={"weights": {"quality": 0.5, "tool_support": 0.2, "latency": 0.1, "cost": 0.2}},
            model_cost=1.5,
            advisory=_valid_advisory(),
        ),
    )
    cfg = load_config(p4, resolve_keys=False)
    assert cfg.advisory is not None
    assert cfg.advisory.selection_policy == "cheapest_adequate"


def test_quality_first_ignores_cost(tmp_path: Path) -> None:
    p = _write_yaml(
        tmp_path,
        _base_yaml(
            routing={"weights": {"quality": 0.6, "tool_support": 0.3, "latency": 0.1}},
            model_cost=None,
            advisory=_valid_advisory(selection_policy="quality_first"),
        ),
    )
    cfg = load_config(p, resolve_keys=False)
    assert cfg.advisory is not None
    assert cfg.advisory.selection_policy == "quality_first"


def test_chat_model_collision_rejected(tmp_path: Path) -> None:
    p = _write_yaml(
        tmp_path,
        _base_yaml(
            model_provider_id="gemini-decision-2",
            routing={"weights": {"quality": 0.5, "tool_support": 0.2, "latency": 0.1, "cost": 0.2}},
            advisory=_valid_advisory(),
        ),
    )
    with pytest.raises(ConfigError, match="collides with advisory decision model"):
        load_config(p, resolve_keys=False)


def test_dedicated_credential_isolation_and_no_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat_sentinel = "CHAT-KEY-SENTINEL-999"
    adv_sentinel = "ADV-KEY-SENTINEL-777"
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", chat_sentinel)
    monkeypatch.delenv("ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY", raising=False)

    path = _write_yaml(
        tmp_path,
        _base_yaml(
            routing={"weights": {"quality": 0.5, "tool_support": 0.2, "latency": 0.1, "cost": 0.2}},
            advisory=_valid_advisory(),
        ),
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config(path, resolve_keys=True)
    msg = str(exc_info.value)
    assert "ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY" in msg
    assert chat_sentinel not in msg

    monkeypatch.setenv("ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY", adv_sentinel)
    cfg = load_config(path, resolve_keys=True)
    resolved = cfg.resolve_advisory_key_material()
    assert resolved["primary"].get_secret_value() == adv_sentinel
    assert adv_sentinel not in repr(resolved)
    assert adv_sentinel not in str(cfg.model_dump())


def test_routing_weights_and_prior_cost_fields() -> None:
    w = RoutingWeights(quality=0.5, tool_support=0.2, latency=0.1, cost=0.2)
    assert w.cost == 0.2
    assert w.model_dump() == {"quality": 0.5, "tool_support": 0.2, "latency": 0.1, "cost": 0.2}

    # Unset cost is omitted from all serialization surfaces.
    w_base = RoutingWeights(quality=0.5, tool_support=0.2, latency=0.3)
    assert "cost" not in w_base.model_dump()
    assert "cost" not in w_base.model_dump(mode="json")

    p_base = RoutingPrior(quality=50, latency_ms=100)
    assert "cost" not in p_base.model_dump()
    assert "cost" not in p_base.model_dump(mode="json")

    # Cost-only weights (baseline sum == 0) must be rejected so baseline scorer never divides by 0.
    with pytest.raises(ValidationError, match="total weight must be greater than zero"):
        RoutingWeights(quality=0.0, tool_support=0.0, latency=0.0, cost=1.0)

    with pytest.raises(ValidationError):
        RoutingPrior(quality=50, latency_ms=100, cost=0.0)


def test_build_effective_config_enforces_advisory_invariants(tmp_path: Path) -> None:
    from free_router.core.snapshot import build_effective_config
    from free_router.storage.models import ManagedConfigRecord, ManagedResourceType

    base_path = _write_yaml(
        tmp_path,
        _base_yaml(
            routing={"weights": {"quality": 0.5, "tool_support": 0.2, "latency": 0.1, "cost": 0.2}},
            model_cost=1.5,
            advisory=_valid_advisory(),
        ),
    )
    base_cfg = load_config(base_path, resolve_keys=False)

    # Admin update removing weights.cost must fail closed.
    bad_routing_rec = ManagedConfigRecord(
        resource_type=ManagedResourceType.ROUTING_POLICY.value,
        resource_key="default",
        value={"weights": {"quality": 0.6, "tool_support": 0.3, "latency": 0.1}},
        revision=1,
        created_at="2026-12-31T00:00:00Z",
        updated_at="2026-12-31T00:00:00Z",
    )
    with pytest.raises(ConfigError, match="weights.cost"):
        build_effective_config(base_cfg, [bad_routing_rec])

    # Admin update introducing a chat-model collision with advisory model must fail closed.
    colliding_model = base_cfg.models[0].model_copy(update={"provider_id": "gemini-decision-2"})
    bad_model_rec = ManagedConfigRecord(
        resource_type=ManagedResourceType.MODEL.value,
        resource_key=colliding_model.id,
        value=colliding_model.model_dump(mode="python"),
        revision=1,
        created_at="2026-12-31T00:00:00Z",
        updated_at="2026-12-31T00:00:00Z",
    )
    with pytest.raises(ConfigError, match="collides with advisory decision model"):
        build_effective_config(base_cfg, [bad_model_rec])


async def test_app_startup_fails_on_missing_advisory_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from free_router.api.main import create_app

    cfg_path = _write_yaml(
        tmp_path,
        _base_yaml(
            routing={"weights": {"quality": 0.5, "tool_support": 0.2, "latency": 0.1, "cost": 0.2}},
            model_cost=1.0,
            advisory=_valid_advisory(),
        ),
    )
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_DB_PATH", str(tmp_path / "router.db"))
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "chat-only-key")
    monkeypatch.delenv("ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY", raising=False)

    app = create_app()
    with pytest.raises(ConfigError, match="ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY"):
        async with app.router.lifespan_context(app):
            pass


def test_advisory_models_absent_from_v1_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from free_router.api.main import create_app

    cfg_path = _write_yaml(
        tmp_path,
        _base_yaml(
            routing={"weights": {"quality": 0.5, "tool_support": 0.2, "latency": 0.1, "cost": 0.2}},
            model_cost=1.0,
            advisory=_valid_advisory(
                fallback_model="gemini-decision-1", fallback_quota=_published_quota()
            ),
        ),
    )
    monkeypatch.setenv("ROUTER_CONFIG_PATH", str(cfg_path))
    monkeypatch.setenv("ROUTER_DB_PATH", str(tmp_path / "router.db"))
    monkeypatch.setenv("GOOGLE_KEY_PRIMARY", "chat-key")
    monkeypatch.setenv("ROUTER_ADVISORY_GOOGLE_KEY_PRIMARY", "advisory-key")
    with TestClient(create_app()) as client:
        ids = {entry["id"] for entry in client.get("/v1/models").json()["data"]}
    assert "gemini-decision-2" not in ids
    assert "gemini-decision-1" not in ids
    assert "google/gemini-decision-2" not in ids
    assert "google/gemini-3.5-flash-lite" in ids


@pytest.mark.parametrize(
    "bad_client_id",
    [
        "",
        " ",
        " leading",
        "trailing ",
        "openhands\n",
        "my agent",
        "agent/1",
        'agent"1',
        "agént",
        "a" * 129,
        "agent\x00id",
        ".leading-dot",
        "-leading-dash",
    ],
)
def test_advisory_disabled_clients_rejects_invalid_identifiers(bad_client_id: str) -> None:
    with pytest.raises(ValidationError, match="disabled_clients"):
        AdvisoryConfig.model_validate(_valid_advisory(disabled_clients=[bad_client_id]))


def test_advisory_disabled_clients_accepts_valid_identifiers_and_rejects_duplicates() -> None:
    cfg = AdvisoryConfig.model_validate(
        _valid_advisory(disabled_clients=["unidentified", "openhands", "app.v1", "agent_01"])
    )
    assert cfg.disabled_clients == ["unidentified", "openhands", "app.v1", "agent_01"]

    with pytest.raises(ValidationError, match="duplicate"):
        AdvisoryConfig.model_validate(_valid_advisory(disabled_clients=["openhands", "openhands"]))
