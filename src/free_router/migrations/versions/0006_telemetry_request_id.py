"""Add nullable request_id column and index to telemetry_observations.

Revision ID: 0006_telemetry_request_id
Revises: 0005_managed_state
Create Date: 2026-12-24 22:45:00.000000

Adds nullable ``request_id`` and ``ix_telemetry_observations_request_id`` for
M7 routing decision explorer search (#32, T156).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_telemetry_request_id"
down_revision: str | None = "0005_managed_state"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add nullable request_id column and index to telemetry_observations."""
    op.add_column("telemetry_observations", sa.Column("request_id", sa.String(), nullable=True))
    op.create_index(
        "ix_telemetry_observations_request_id",
        "telemetry_observations",
        ["request_id"],
    )


def downgrade() -> None:
    """Drop request_id index and column from telemetry_observations."""
    op.drop_index("ix_telemetry_observations_request_id", table_name="telemetry_observations")
    with op.batch_alter_table("telemetry_observations") as batch_op:
        batch_op.drop_column("request_id")
