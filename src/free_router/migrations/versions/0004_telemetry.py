"""Add telemetry tables

Revision ID: 0004_telemetry
Revises: 0003_model_status_threshold
Create Date: 2026-11-29 20:47:00.000000

Adds ``telemetry_observations`` for per-request metadata and
``telemetry_aggregates`` for EWMA state. Both tables store **metadata only** –
no prompt or completion text (CONSTITUTION §9.1).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_telemetry"
down_revision: str | None = "0003_model_status_threshold"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create telemetry_aggregates and telemetry_observations tables."""
    op.create_table(
        "telemetry_aggregates",
        sa.Column("provider", sa.String(), primary_key=True),
        sa.Column("model_id", sa.String(), primary_key=True),
        sa.Column("latency_ms", sa.Float(), nullable=True),
        sa.Column("ttfb_ms", sa.Float(), nullable=True),
        sa.Column("success_rate", sa.Float(), nullable=True),
        sa.Column("tool_success_rate", sa.Float(), nullable=True),
        sa.Column("quota_error_ratio", sa.Float(), nullable=True),
        sa.Column("latency_samples", sa.Integer(), nullable=False),
        sa.Column("outcome_samples", sa.Integer(), nullable=False),
        sa.Column("tool_samples", sa.Integer(), nullable=False),
        sa.Column("quota_samples", sa.Integer(), nullable=False),
        sa.Column("latency_updated_at", sa.String(), nullable=True),
        sa.Column("ttfb_updated_at", sa.String(), nullable=True),
        sa.Column("outcome_updated_at", sa.String(), nullable=True),
        sa.Column("tool_updated_at", sa.String(), nullable=True),
        sa.Column("quota_updated_at", sa.String(), nullable=True),
        sa.Column("updated_at", sa.String(), nullable=False),
    )

    op.create_table(
        "telemetry_observations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("model_id", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Float(), nullable=True),
        sa.Column("ttfb_ms", sa.Float(), nullable=True),
        sa.Column("tool_requested", sa.Boolean(), nullable=False),
        sa.Column("tool_valid", sa.Boolean(), nullable=True),
        sa.Column("structured_requested", sa.Boolean(), nullable=False),
        sa.Column("structured_valid", sa.Boolean(), nullable=True),
        sa.Column("reserved_tokens", sa.Integer(), nullable=True),
        sa.Column("actual_tokens", sa.Integer(), nullable=True),
        sa.Column("decision", sa.JSON(), nullable=True),
    )
    op.create_index(
        "ix_telemetry_observations_created_at",
        "telemetry_observations",
        ["created_at"],
    )
    op.create_index(
        "ix_telemetry_observations_provider_model_created_at",
        "telemetry_observations",
        ["provider", "model_id", "created_at"],
    )


def downgrade() -> None:
    """Drop telemetry tables."""
    op.drop_index(
        "ix_telemetry_observations_provider_model_created_at",
        table_name="telemetry_observations",
    )
    op.drop_index(
        "ix_telemetry_observations_created_at",
        table_name="telemetry_observations",
    )
    op.drop_table("telemetry_observations")
    op.drop_table("telemetry_aggregates")
