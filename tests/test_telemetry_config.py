"""Tests for TelemetryConfig and its integration with Config.

Covers:
- Default values when present.
- Validation of field constraints (gt=0, ge=1, ge=0.0 le=1.0).
- Optional absence from Config (telemetry=None by default).
- Forbidding unknown keys (strict extra="forbid").
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from free_router.core.config import TelemetryConfig, load_config

SHIPPED_CONFIG = Path(__file__).resolve().parent.parent / "config.yaml"


class TestTelemetryConfigDefaults:
    def test_defaults(self) -> None:
        cfg = TelemetryConfig()
        assert cfg.half_life_seconds == 3600.0
        assert cfg.min_samples == 5
        assert cfg.reliability_floor == 0.5
        assert cfg.retention_days == 30
        assert cfg.max_observations == 10_000


class TestTelemetryConfigValidation:
    def test_half_life_must_be_positive(self) -> None:
        with pytest.raises(ValidationError):
            TelemetryConfig(half_life_seconds=0.0)

    def test_half_life_negative_rejected(self) -> None:
        with pytest.raises(ValidationError):
            TelemetryConfig(half_life_seconds=-1.0)

    def test_min_samples_must_be_at_least_one(self) -> None:
        with pytest.raises(ValidationError):
            TelemetryConfig(min_samples=0)

    def test_reliability_floor_bounds(self) -> None:
        with pytest.raises(ValidationError):
            TelemetryConfig(reliability_floor=-0.1)
        with pytest.raises(ValidationError):
            TelemetryConfig(reliability_floor=1.1)

    def test_retention_days_must_be_positive(self) -> None:
        with pytest.raises(ValidationError):
            TelemetryConfig(retention_days=0)

    def test_max_observations_must_be_positive(self) -> None:
        with pytest.raises(ValidationError):
            TelemetryConfig(max_observations=0)

    def test_extra_fields_forbidden(self) -> None:
        with pytest.raises(ValidationError):
            TelemetryConfig(unknown_field="value")  # type: ignore[call-arg]


class TestTelemetryConfigCustomValues:
    def test_custom_values(self) -> None:
        cfg = TelemetryConfig(
            half_life_seconds=120.0,
            min_samples=10,
            reliability_floor=0.8,
            retention_days=7,
            max_observations=500,
        )
        assert cfg.half_life_seconds == 120.0
        assert cfg.min_samples == 10
        assert cfg.reliability_floor == 0.8
        assert cfg.retention_days == 7
        assert cfg.max_observations == 500


class TestTelemetryOptIn:
    def test_absent_block_means_disabled(self, tmp_path: Path) -> None:
        document = yaml.safe_load(SHIPPED_CONFIG.read_text(encoding="utf-8"))
        document.pop("telemetry")
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(document), encoding="utf-8")

        config = load_config(path, resolve_keys=False)

        assert config.telemetry is None

    def test_present_block_means_enabled(self, tmp_path: Path) -> None:
        document = yaml.safe_load(SHIPPED_CONFIG.read_text(encoding="utf-8"))
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(document), encoding="utf-8")

        config = load_config(path, resolve_keys=False)

        assert config.telemetry is not None
        assert config.telemetry.min_samples == 5
