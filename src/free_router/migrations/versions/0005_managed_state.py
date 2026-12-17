"""Add M6 managed state tables

Revision ID: 0005_managed_state
Revises: 0004_telemetry
Create Date: 2026-12-16 19:20:00.000000

Adds ``config_revisions``, ``managed_configs``, ``provider_key_envelopes``,
and ``audit_events`` for M6 Batch 1 (#30).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0005_managed_state"
down_revision: str | None = "0004_telemetry"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create managed configuration, provider-key envelope, and audit tables."""
    op.create_table(
        "config_revisions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_config_revisions_singleton"),
    )
    op.execute(
        sa.text(
            "INSERT INTO config_revisions (id, revision, updated_at) VALUES (1, 0, :updated_at)"
        ).bindparams(updated_at=datetime.now(UTC).isoformat())
    )

    op.create_table(
        "managed_configs",
        sa.Column("resource_type", sa.String(), nullable=False),
        sa.Column("resource_key", sa.String(), nullable=False),
        sa.Column("value", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("resource_type", "resource_key"),
    )

    op.create_table(
        "provider_key_envelopes",
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("alias", sa.String(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("key_version_id", sa.String(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("provider", "alias"),
    )
    op.create_index(
        "ix_provider_key_envelopes_key_version_id",
        "provider_key_envelopes",
        ["key_version_id"],
    )

    op.create_table(
        "audit_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("occurred_at", sa.String(), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("resource_type", sa.String(), nullable=False),
        sa.Column("resource_id", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("correlation_id", sa.String(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=True),
        sa.Column("changed_fields", sa.JSON(), nullable=True),
        sa.Column("key_version_id", sa.String(), nullable=True),
        sa.Column("reason_code", sa.String(), nullable=True),
    )
    op.create_index("ix_audit_events_occurred_at", "audit_events", ["occurred_at"])
    op.create_index("ix_audit_events_correlation_id", "audit_events", ["correlation_id"])
    op.create_index(
        "ix_audit_events_resource_occurred_at",
        "audit_events",
        ["resource_type", "resource_id", "occurred_at"],
    )


def downgrade() -> None:
    """Drop managed state tables."""
    op.drop_index("ix_audit_events_resource_occurred_at", table_name="audit_events")
    op.drop_index("ix_audit_events_correlation_id", table_name="audit_events")
    op.drop_index("ix_audit_events_occurred_at", table_name="audit_events")
    op.drop_table("audit_events")

    op.drop_index(
        "ix_provider_key_envelopes_key_version_id",
        table_name="provider_key_envelopes",
    )
    op.drop_table("provider_key_envelopes")

    op.drop_table("managed_configs")
    op.drop_table("config_revisions")
