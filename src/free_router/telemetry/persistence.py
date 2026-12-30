"""SQLite persistence for telemetry observations and aggregates."""

from __future__ import annotations

import json
import logging
import math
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
from free_router.storage.models import (
    DecisionDetailRecord,
    DecisionQuery,
    DecisionSummaryRecord,
    LatencySummary,
    ModelMetricsAggregate,
    ObservationSummary,
    TokenEstimationSummary,
    WindowedStatsSummary,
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
            "request_id": obs.request_id,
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

    async def summarize_window(
        self,
        window: str,
        *,
        now: datetime | None = None,
        connection: AsyncConnection | None = None,
    ) -> WindowedStatsSummary:
        """Return time-windowed request statistics with linear-interpolation percentiles."""
        if connection is not None:
            return await self._summarize_window_on(connection, window, now=now)
        async with self._engine.connect() as conn:
            return await self._summarize_window_on(conn, window, now=now)

    async def _summarize_window_on(
        self,
        conn: AsyncConnection,
        window: str,
        *,
        now: datetime | None,
    ) -> WindowedStatsSummary:
        window_seconds = _WINDOW_SECONDS.get(window)
        until_dt = _to_utc(now) if now is not None else datetime.now(UTC)
        since_dt = (
            until_dt - timedelta(seconds=window_seconds) if window_seconds is not None else None
        )
        filters = [telemetry_observations_table.c.created_at < until_dt.isoformat()]
        if since_dt is not None:
            filters.append(telemetry_observations_table.c.created_at >= since_dt.isoformat())

        stmt = sa.select(
            telemetry_observations_table.c.created_at,
            telemetry_observations_table.c.provider,
            telemetry_observations_table.c.model_id,
            telemetry_observations_table.c.outcome,
            telemetry_observations_table.c.latency_ms,
            telemetry_observations_table.c.reserved_tokens,
            telemetry_observations_table.c.actual_tokens,
        ).where(*filters)
        rows = (await conn.execute(stmt)).mappings().all()

        total = len(rows)
        by_outcome: dict[str, int] = {}
        by_provider: dict[str, int] = {}
        by_model: dict[str, int] = {}
        latencies: list[float] = []
        est_ratios: list[float] = []
        reserved_vals: list[int] = []
        actual_vals: list[int] = []
        timestamps: list[datetime] = []

        for r in rows:
            outcome = str(r["outcome"])
            provider = str(r["provider"])
            model_id = str(r["model_id"])
            by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
            by_provider[provider] = by_provider.get(provider, 0) + 1
            by_model[model_id] = by_model.get(model_id, 0) + 1

            lat = r["latency_ms"]
            if isinstance(lat, (int, float)) and not isinstance(lat, bool):
                latencies.append(float(lat))

            res_tok = r["reserved_tokens"]
            act_tok = r["actual_tokens"]
            if (
                isinstance(res_tok, int)
                and not isinstance(res_tok, bool)
                and isinstance(act_tok, int)
                and not isinstance(act_tok, bool)
            ):
                est_ratios.append(abs(act_tok - res_tok) / max(act_tok, 1))
                reserved_vals.append(res_tok)
                actual_vals.append(act_tok)

            if window_seconds is None:
                parsed = _parse_utc(r["created_at"])
                if parsed is not None:
                    timestamps.append(parsed)

        latencies.sort()
        lat_summary = LatencySummary(
            avg_ms=(sum(latencies) / len(latencies)) if latencies else None,
            p50_ms=_percentile(latencies, 0.50),
            p95_ms=_percentile(latencies, 0.95),
            samples=len(latencies),
        )
        tok_summary = TokenEstimationSummary(
            avg_error_ratio=(sum(est_ratios) / len(est_ratios)) if est_ratios else None,
            samples=len(est_ratios),
            mean_reserved_tokens=(sum(reserved_vals) / len(reserved_vals))
            if reserved_vals
            else None,
            mean_actual_tokens=(sum(actual_vals) / len(actual_vals)) if actual_vals else None,
        )

        rpm: float | None
        if total == 0:
            rpm = 0.0
        elif window_seconds is not None:
            rpm = round(total / (window_seconds / 60.0), 4)
        elif len(timestamps) >= 2:
            span = (max(timestamps) - min(timestamps)).total_seconds()
            rpm = round(total / (span / 60.0), 4) if span > 0 else None
        else:
            rpm = None

        return WindowedStatsSummary(
            window=window,
            window_seconds=window_seconds,
            since=since_dt.isoformat() if since_dt is not None else None,
            until=until_dt.isoformat(),
            total_requests=total,
            requests_per_minute=rpm,
            by_outcome=by_outcome,
            by_provider=by_provider,
            by_model=by_model,
            latency=lat_summary,
            token_estimation=tok_summary,
        )

    async def list_decisions(
        self,
        query: DecisionQuery,
        *,
        connection: AsyncConnection | None = None,
    ) -> tuple[list[DecisionSummaryRecord], int]:
        """List non-null ``free`` routing decision observations newest-first."""
        if connection is not None:
            return await self._list_decisions_on(connection, query)
        async with self._engine.connect() as conn:
            return await self._list_decisions_on(conn, query)

    async def _list_decisions_on(
        self,
        conn: AsyncConnection,
        query: DecisionQuery,
    ) -> tuple[list[DecisionSummaryRecord], int]:
        filters = _decision_filters(query)
        count_stmt = (
            sa.select(sa.func.count()).select_from(telemetry_observations_table).where(*filters)
        )
        total = int((await conn.execute(count_stmt)).scalar_one())

        stmt = (
            _select_observations_with_raw_decision()
            .where(*filters)
            .order_by(
                telemetry_observations_table.c.created_at.desc(),
                telemetry_observations_table.c.id.desc(),
            )
            .limit(query.limit)
            .offset(query.offset)
        )
        rows = (await conn.execute(stmt)).mappings().all()
        items = [_row_to_decision_summary(r) for r in rows]
        return items, total

    async def get_decision(
        self,
        decision_id: int,
        *,
        connection: AsyncConnection | None = None,
    ) -> DecisionDetailRecord | None:
        """Fetch full metadata-only detail for one ``free`` decision, or ``None``."""
        if connection is not None:
            return await self._get_decision_on(connection, decision_id)
        async with self._engine.connect() as conn:
            return await self._get_decision_on(conn, decision_id)

    async def _get_decision_on(
        self,
        conn: AsyncConnection,
        decision_id: int,
    ) -> DecisionDetailRecord | None:
        stmt = _select_observations_with_raw_decision().where(
            telemetry_observations_table.c.id == decision_id,
            _decision_not_null_clause(telemetry_observations_table.c.decision),
        )
        row = (await conn.execute(stmt)).mappings().first()
        if row is None:
            return None
        return _row_to_decision_detail(row)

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


def _select_observations_with_raw_decision() -> sa.Select[Any]:
    """Select observations with ``decision`` left as raw SQLite text.

    Selecting the SQLAlchemy ``JSON`` column directly runs its JSON result
    processor, which raises ``JSONDecodeError`` on malformed legacy rows before
    :func:`_normalize_decision` can turn them into ``legacy: true, decision:
    null``. Casting to text keeps the tolerant normalization in charge.
    """
    t = telemetry_observations_table
    columns: list[Any] = [column for column in t.c if column.name != "decision"]
    columns.append(sa.cast(t.c.decision, sa.Text).label("decision"))
    return sa.select(*columns)


_WINDOW_SECONDS: dict[str, int | None] = {
    "1h": 3600,
    "24h": 86400,
    "7d": 604800,
    "30d": 2592000,
    "all": None,
}

_MODERN_DECISION_KEYS = ("requested", "score", "contributions", "estimates", "excluded")


def _to_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _parse_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return _to_utc(datetime.fromisoformat(raw.replace("Z", "+00:00")))
    except ValueError:
        return None


def _percentile(sorted_values: list[float], q: float) -> float | None:
    """Linear-interpolation percentile over pre-sorted values."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_values[lo]
    weight = pos - lo
    return sorted_values[lo] * (1.0 - weight) + sorted_values[hi] * weight


def _decision_not_null_clause(col: Any) -> Any:
    """Match rows whose decision is neither SQL NULL nor JSON literal ``null``.

    SQLAlchemy's SQLite ``JSON`` type serializes Python ``None`` as the JSON
    string ``'null'``, which passes ``IS NOT NULL``. Malformed non-JSON legacy
    values remain included so they surface as ``legacy: true, decision: null``.
    """
    return sa.and_(
        col.is_not(None),
        sa.or_(
            sa.func.json_valid(col) != 1,
            sa.func.json_type(col) != "null",
        ),
    )


def _decision_filters(query: DecisionQuery) -> list[Any]:
    t = telemetry_observations_table.c
    filters: list[Any] = [_decision_not_null_clause(t.decision)]
    if query.request_id is not None:
        filters.append(t.request_id == query.request_id)
    if query.provider is not None:
        filters.append(t.provider == query.provider)
    if query.outcome is not None:
        filters.append(t.outcome == query.outcome)
    if query.since is not None:
        filters.append(t.created_at >= _to_utc(query.since).isoformat())
    if query.until is not None:
        filters.append(t.created_at < _to_utc(query.until).isoformat())
    if query.model is not None:
        # Guard against malformed/non-object legacy JSON stored in SQLite.
        selected_expr = sa.case(
            (
                sa.and_(
                    sa.func.json_valid(t.decision) == 1,
                    sa.func.json_type(t.decision) == "object",
                ),
                sa.func.json_extract(t.decision, "$.selected"),
            ),
            else_=None,
        )
        filters.append(selected_expr == query.model)
    return filters


def _normalize_decision(
    raw: Any,
) -> tuple[dict[str, Any] | None, bool, str | None, float | None, int | None]:
    """Normalize a stored ``decision`` JSON payload, tolerating legacy M5/M6 rows.

    Returns ``(normalized_decision, legacy, selected, score, excluded_count)``.
    """
    parsed: Any = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return None, True, None, None, None
    if not isinstance(parsed, dict):
        return None, True, None, None, None

    legacy = any(key not in parsed for key in _MODERN_DECISION_KEYS)
    selected_raw = parsed.get("selected")
    selected = str(selected_raw) if isinstance(selected_raw, str) else None
    score_raw = parsed.get("score")
    score = (
        float(score_raw)
        if isinstance(score_raw, (int, float)) and not isinstance(score_raw, bool)
        else None
    )
    excluded_raw = parsed.get("excluded")
    excluded_count = len(excluded_raw) if isinstance(excluded_raw, list) else None

    normalized: dict[str, Any] = {
        "requested": parsed.get("requested"),
        "selected": selected,
        "score": score,
        "weights": parsed.get("weights"),
        "contributions": parsed.get("contributions"),
        "estimates": parsed.get("estimates"),
        "candidates": parsed.get("candidates"),
        "excluded": excluded_raw if isinstance(excluded_raw, list) else None,
    }
    return normalized, legacy, selected, score, excluded_count


def _row_to_decision_summary(row: sa.RowMapping) -> DecisionSummaryRecord:
    _normalized, legacy, selected, score, excluded_count = _normalize_decision(row["decision"])
    return DecisionSummaryRecord(
        id=int(row["id"]),
        request_id=row["request_id"],
        created_at=str(row["created_at"]),
        provider=str(row["provider"]),
        model_id=str(row["model_id"]),
        outcome=str(row["outcome"]),
        http_status=row["http_status"],
        latency_ms=row["latency_ms"],
        ttfb_ms=row["ttfb_ms"],
        reserved_tokens=row["reserved_tokens"],
        actual_tokens=row["actual_tokens"],
        selected=selected,
        score=score,
        excluded_count=excluded_count,
        legacy=legacy,
    )


def _row_to_decision_detail(row: sa.RowMapping) -> DecisionDetailRecord:
    normalized, legacy, selected, score, excluded_count = _normalize_decision(row["decision"])
    return DecisionDetailRecord(
        id=int(row["id"]),
        request_id=row["request_id"],
        created_at=str(row["created_at"]),
        provider=str(row["provider"]),
        model_id=str(row["model_id"]),
        outcome=str(row["outcome"]),
        http_status=row["http_status"],
        latency_ms=row["latency_ms"],
        ttfb_ms=row["ttfb_ms"],
        reserved_tokens=row["reserved_tokens"],
        actual_tokens=row["actual_tokens"],
        selected=selected,
        score=score,
        excluded_count=excluded_count,
        legacy=legacy,
        tool_requested=bool(row["tool_requested"]),
        tool_valid=row["tool_valid"],
        structured_requested=bool(row["structured_requested"]),
        structured_valid=row["structured_valid"],
        decision=normalized,
    )
