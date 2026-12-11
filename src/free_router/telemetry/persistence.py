"""SQLite persistence for telemetry observations and aggregates."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from free_router.core.telemetry import Observation
from free_router.db.schema import (
    telemetry_aggregates_table,
    telemetry_observations_table,
)

__all__ = ["TelemetryStore"]

logger = logging.getLogger(__name__)


class TelemetryStore:
    """Durable SQLite store for telemetry data."""

    def __init__(
        self,
        engine: AsyncEngine,
        retention_days: int = 30,
        max_observations: int = 10_000,
    ) -> None:
        self._engine = engine
        self._retention_days = retention_days
        self._max_observations = max_observations

    @staticmethod
    def _observation_values(obs: Observation) -> dict[str, Any]:
        """Render an observation as the row values persisted for it."""
        return {
            "created_at": obs.recorded_at.isoformat(),
            "provider": obs.provider,
            "model_id": obs.model_id,
            "outcome": obs.outcome.value,
            "http_status": obs.http_status,
            "latency_ms": obs.latency_ms,
            "ttfb_ms": obs.ttfb_ms,
            "tool_requested": obs.tool_requested,
            "tool_valid": obs.tool_valid,
            "structured_requested": obs.structured_requested,
            "structured_valid": obs.structured_valid,
            "reserved_tokens": obs.reserved_tokens,
            "actual_tokens": obs.actual_tokens,
            "decision": obs.decision,
        }

    async def record_observation(self, obs: Observation) -> None:
        """Append one observation row."""
        async with self._engine.begin() as conn:
            await conn.execute(
                telemetry_observations_table.insert().values(**self._observation_values(obs))
            )

    async def write_observation(
        self, obs: Observation, aggregate_row: dict[str, Any] | None
    ) -> None:
        """Insert one observation and upsert its aggregate in a single transaction.

        The two writes describe the same event, so committing one without the
        other would leave the durable history and the durable estimate
        disagreeing after a crash.
        """
        async with self._engine.begin() as conn:
            await conn.execute(
                telemetry_observations_table.insert().values(**self._observation_values(obs))
            )
            if aggregate_row is not None:
                stmt = sqlite_insert(telemetry_aggregates_table).values(**aggregate_row)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["provider", "model_id"],
                    set_={
                        k: stmt.excluded[k]
                        for k in aggregate_row
                        if k not in ("provider", "model_id")
                    },
                )
                await conn.execute(stmt)

    async def upsert_aggregate(self, row: dict[str, Any]) -> None:
        """Upsert the aggregate row for (provider, model_id)."""
        stmt = sqlite_insert(telemetry_aggregates_table).values(**row)
        stmt = stmt.on_conflict_do_update(
            index_elements=["provider", "model_id"],
            set_={k: stmt.excluded[k] for k in row if k not in ("provider", "model_id")},
        )
        async with self._engine.begin() as conn:
            await conn.execute(stmt)

    async def load_aggregates(self) -> list[dict[str, Any]]:
        """Return all aggregate rows as plain dicts."""
        async with self._engine.connect() as conn:
            result = await conn.execute(sa.select(telemetry_aggregates_table))
            return [dict(r._mapping) for r in result]

    async def prune_observations(self) -> int:
        """Remove observations exceeding age or count retention limits."""
        cutoff = (datetime.now(UTC) - timedelta(days=self._retention_days)).isoformat()
        deleted = 0

        async with self._engine.begin() as conn:
            # 1. Age-based pruning
            res1 = await conn.execute(
                telemetry_observations_table.delete().where(
                    telemetry_observations_table.c.created_at < cutoff
                )
            )
            deleted += res1.rowcount

            # 2. Count-based pruning
            cnt_res = await conn.execute(
                sa.select(sa.func.count()).select_from(telemetry_observations_table)
            )
            total: int = cnt_res.scalar_one()
            surplus = total - self._max_observations
            if surplus > 0:
                subq = (
                    sa.select(telemetry_observations_table.c.id)
                    .order_by(telemetry_observations_table.c.id.asc())
                    .limit(surplus)
                    .scalar_subquery()
                )
                res2 = await conn.execute(
                    telemetry_observations_table.delete().where(
                        telemetry_observations_table.c.id.in_(subq)
                    )
                )
                deleted += res2.rowcount

        return deleted
