"""Schema guard for the M5 telemetry tables (T094).

No column may be able to hold prompt, completion, tool or image payload. The
observation row stores outcome metadata only; the aggregate row stores EWMA
state. This test enumerates both tables so a future column cannot be added
without confronting the privacy boundary in CONSTITUTION §9.1.
"""

from __future__ import annotations

from free_router.db.schema import telemetry_aggregates_table, telemetry_observations_table


def _columns(table: object) -> set[str]:
    return {column.name for column in table.columns}  # type: ignore[attr-defined]


def test_aggregate_columns_are_estimates_only() -> None:
    assert _columns(telemetry_aggregates_table) == {
        "provider",
        "model_id",
        "latency_ms",
        "ttfb_ms",
        "success_rate",
        "tool_success_rate",
        "quota_error_ratio",
        "latency_samples",
        "outcome_samples",
        "tool_samples",
        "quota_samples",
        "latency_updated_at",
        "ttfb_updated_at",
        "outcome_updated_at",
        "tool_updated_at",
        "quota_updated_at",
        "updated_at",
    }


def test_observation_columns_carry_no_payload() -> None:
    assert _columns(telemetry_observations_table) == {
        "id",
        "request_id",
        "created_at",
        "provider",
        "model_id",
        "outcome",
        "http_status",
        "latency_ms",
        "ttfb_ms",
        "tool_requested",
        "tool_valid",
        "structured_requested",
        "structured_valid",
        "reserved_tokens",
        "actual_tokens",
        "decision",
    }
    forbidden = {"prompt", "completion", "content", "messages", "tools", "image", "body"}
    assert not (_columns(telemetry_observations_table) & forbidden)
