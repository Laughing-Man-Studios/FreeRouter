"""Tests for ProviderTemplate validation, catalog loading, and packaged YAML (T167, T171)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from free_router.providers.base import supported_providers
from free_router.providers.templates import (
    ProviderTemplate,
    TemplateCatalogError,
    load_template_catalog,
)


def _valid_openai_template(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "name": "acme_llm",
        "display_name": "Acme LLM",
        "protocol": "openai_compatible",
        "base_url": "https://api.acme.test",
    }
    data.update(overrides)
    return data


def test_template_rejects_secrets_env_override_and_key_cap() -> None:
    for forbidden in (
        "api_key",
        "api_keys",
        "secret",
        "token",
        "key_cap",
        "env_var",
        "env_var_name",
    ):
        with pytest.raises(ValidationError, match="forbidden"):
            ProviderTemplate.model_validate(_valid_openai_template(**{forbidden: "x"}))


def test_template_rejects_insecure_url_disallowed_headers_and_collisions() -> None:
    with pytest.raises(ValidationError, match="https://"):
        ProviderTemplate.model_validate(_valid_openai_template(base_url="http://api.acme.test"))

    with pytest.raises(ValidationError, match="allowlist"):
        ProviderTemplate.model_validate(
            _valid_openai_template(extra_headers={"Authorization": "Bearer nope"})
        )

    with pytest.raises(ValidationError, match="shadow"):
        ProviderTemplate.model_validate(_valid_openai_template(name="google"))

    with pytest.raises(ValidationError, match="existing custom adapter"):
        ProviderTemplate.model_validate(
            {"name": "unknown_custom", "display_name": "X", "protocol": "custom"}
        )


def test_packaged_catalog_contains_all_seven_templates() -> None:
    catalog = load_template_catalog()
    names = {tpl.name for tpl in catalog.list_sorted()}
    assert names == {
        "cerebras",
        "google",
        "groq",
        "mistral",
        "openrouter",
        "sambanova",
        "zai",
    }
    # Raw catalog entries do NOT become supported providers automatically.
    assert supported_providers() == frozenset({"google", "mistral"})

    for name in ("cerebras", "sambanova", "openrouter", "zai"):
        tpl = catalog.get(name)
        assert tpl is not None
        assert tpl.protocol == "openai_compatible"
        assert tpl.status == "draft"
        assert tpl.compliance.pooling_policy == "unknown"

    groq = catalog.get("groq")
    assert groq is not None
    assert groq.protocol == "openai_compatible"
    assert groq.status == "validated"
    assert groq.compliance.pooling_policy == "unknown"

    for name in ("google", "mistral"):
        tpl = catalog.get(name)
        assert tpl is not None
        assert tpl.protocol == "custom"


def test_extra_templates_dir_loads_and_detects_collision(tmp_path: Path) -> None:
    extra = tmp_path / "templates"
    extra.mkdir()
    (extra / "synth.yaml").write_text(
        """
name: synth
display_name: Synth
protocol: openai_compatible
base_url: https://api.synth.test
""",
        encoding="utf-8",
    )
    catalog = load_template_catalog(extra_dir=extra)
    assert catalog.get("synth") is not None

    (extra / "groq.yaml").write_text(
        """
name: groq
display_name: Duplicate Groq
protocol: openai_compatible
base_url: https://api.dup.test
""",
        encoding="utf-8",
    )
    with pytest.raises(TemplateCatalogError, match="collides"):
        load_template_catalog(extra_dir=extra)
