"""SQLite persistence for telemetry observations and aggregates."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from free_router.core.telemetry import Observation
from free_router.db.schema import (
    telemetry_aggregates_table,
    telemetry_observations_table,
)
from free_router.storage.models import ModelMetricsAggregate, ObservationSummary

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

    @staticmethod
    async def _insert_observation(conn: AsyncConnection, obs: Observation) -> None:
        await conn.execute(
            telemetry_observations_table.insert().values(**TelemetryStore._observation_values(obs))
        )

    @staticmethod
    async def _upsert_aggregate_on(conn: AsyncConnection, row: dict[str, Any]) -> None:
        stmt = sqlite_insert(telemetry_aggregates_table).values(**row)
        stmt = stmt.on_conflict_do_update(
            index_elements=["provider", "model_id"],
            set_={k: stmt.excluded[k] for k in row if k not in ("provider", "model_id")},
        )
        await conn.execute(stmt)

    async def record_observation(
        self, obs: Observation, *, connection: AsyncConnection | None = None
    ) -> None:
        """Append one observation row."""
        if connection is not None:
            await self._insert_observation(connection, obs)
            return
        async with self._engine.begin() as conn:
            await self._insert_observation(conn, obs)

    async def write_observation(
        self,
        obs: Observation,
        aggregate_row: dict[str, Any] | None,
        *,
        connection: AsyncConnection | None = None,
    ) -> None:
        """Insert one observation and upsert its aggregate in a single transaction.

        The two writes describe the same event, so committing one without the
        other would leave the durable history and the durable estimate
        disagreeing after a crash.
        """
        if connection is not None:
            await self._write_observation_on(connection, obs, aggregate_row)
            return
        async with self._engine.begin() as conn:
            await self._write_observation_on(conn, obs, aggregate_row)

    async def _write_observation_on(
        self,
        conn: AsyncConnection,
        obs: Observation,
        aggregate_row: dict[str, Any] | None,
    ) -> None:
        await self._insert_observation(conn, obs)
        if aggregate_row is not None:
            await self._upsert_aggregate_on(conn, aggregate_row)

    async def upsert_aggregate(
        self, row: dict[str, Any], *, connection: AsyncConnection | None = None
    ) -> None:
        """Upsert the aggregate row for (provider, model_id)."""
        if connection is not None:
            await self._upsert_aggregate_on(connection, row)
            return
        async with self._engine.begin() as conn:
            await self._upsert_aggregate_on(conn, row)

    async def load_aggregates(
        self, *, connection: AsyncConnection | None = None
    ) -> list[dict[str, Any]]:
        """Return all aggregate rows as plain dicts."""
        if connection is not None:
            result = await connection.execute(sa.select(telemetry_aggregates_table))
            return [dict(r._mapping) for r in result]
        async with self._engine.connect() as conn:
            result = await conn.execute(sa.select(telemetry_aggregates_table))
            return [dict(r._mapping) for r in result]

    async def list_model_aggregates(
        self, *, connection: AsyncConnection | None = None
    ) -> list[ModelMetricsAggregate]:
        """Return typed EWMA aggregate read models for Admin statistics."""
        rows = await self._load_aggregates(connection=connection)
        return [
            ModelMetricsAggregate(
                provider=str(r["provider"]),
                model_id=str(r["model_id"]),
                latency_ms=r["latency_ms"],
                ttfb_ms=r["ttfb_ms"],
                success_rate=r["success_rate"],
                tool_success_rate=r["tool_success_rate"],
                quota_error_ratio=r["quota_error_ratio"],
                latency_samples=int(r["latency_samples"]),
                outcome_samples=int(r["outcome_samples"]),
                tool_samples=int(r["tool_samples"]),
                quota_samples=int(r["quota_samples"]),
                latency_updated_at=r["latency_updated_at"],
                ttfb_updated_at=r["ttfb_updated_at"],
                outcome_updated_at=r["outcome_updated_at"],
                tool_updated_at=r["tool_updated_at"],
                quota_updated_at=r["quota_updated_at"],
                updated_at=str(r["updated_at"]),
            )
            for r in rows
        ]

    async def summarize_observations(
        self,
        *,
        since: datetime | None = None,
        connection: AsyncConnection | None = None,
    ) -> ObservationSummary:
        """Return aggregate request statistics (metadata-only, no content)."""
        if connection is not None:
            return await self._summarize_on(connection, since=since)
        async with self._engine.connect() as conn:
            return await self._summarize_on(conn, since=since)

    async def _load_aggregates(
        self, *, connection: AsyncConnection | None = None
    ) -> list[dict[str, Any]]:
        return await self.load_aggregates(connection=connection)

    async def _summarize_on(
        self,
        conn: AsyncConnection,
        *,
        since: datetime | None,
    ) -> ObservationSummary:
        filters = []
        if since is not None:
            since_utc = (
                since.astimezone(UTC) if since.tzinfo is not None else since.replace(tzinfo=UTC)
            )
            filters.append(telemetry_observations_table.c.created_at >= since_utc.isoformat())

        totals_stmt = sa.select(
            sa.func.count().label("total"),
            sa.func.avg(telemetry_observations_table.c.latency_ms).label("avg_latency_ms"),
        )
        if filters:
            totals_stmt = totals_stmt.where(*filters)
        totals_row = (await conn.execute(totals_stmt)).mappings().one()

        async def _grouped(col: Any) -> dict[str, int]:
            stmt = sa.select(col.label("k"), sa.func.count().label("c")).group_by(col)
            if filters:
                stmt = stmt.where(*filters)
            res = await conn.execute(stmt)
            return {str(r["k"]): int(r["c"]) for r in res.mappings()}

        avg_raw = totals_row["avg_latency_ms"]
        return ObservationSummary(
            total_requests=int(totals_row["total"]),
            by_outcome=await _grouped(telemetry_observations_table.c.outcome),
            by_provider=await _grouped(telemetry_observations_table.c.provider),
            by_model=await _grouped(telemetry_observations_table.c.model_id),
            avg_latency_ms=float(avg_raw) if avg_raw is not None else None,
        )

    async def prune_observations(self, *, connection: AsyncConnection | None = None) -> int:
        """Remove observations exceeding age or count retention limits."""
        cutoff = (datetime.now(UTC) - timedelta(days=self._retention_days)).isoformat()
        if connection is not None:
            return await self._prune_on(connection, cutoff)
        async with self._engine.begin() as conn:
            return await self._prune_on(conn, cutoff)

    async def _prune_on(self, conn: AsyncConnection, cutoff: str) -> int:
        deleted = 0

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
