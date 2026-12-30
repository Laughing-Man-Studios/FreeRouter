"""SQLite concrete implementation of :class:`free_router.storage.StorageBackend`."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from free_router.db.schema import (
    audit_events_table,
    config_revisions_table,
    managed_configs_table,
    provider_key_envelopes_table,
)
from free_router.migrations import head_revision
from free_router.quota.persistence import QuotaStateStore
from free_router.storage.errors import (
    DuplicateRecordError,
    RecordNotFoundError,
    RevisionConflictError,
    StorageError,
    StorageIntegrityError,
    StorageUnavailableError,
)
from free_router.storage.models import (
    AuditEventInput,
    AuditEventRecord,
    AuditOutcome,
    AuditQuery,
    DecisionDetailRecord,
    DecisionQuery,
    DecisionSummaryRecord,
    ManagedConfigRecord,
    ModelMetricsAggregate,
    ObservationSummary,
    ProviderKeyEnvelopeRecord,
    ProviderKeyMetadata,
    ReencryptedEnvelope,
    StorageHealth,
    WindowedStatsSummary,
)
from free_router.telemetry.persistence import TelemetryStore

if TYPE_CHECKING:
    from free_router.core.telemetry import Observation

__all__ = [
    "SqliteAuditRepository",
    "SqliteManagedConfigRepository",
    "SqliteMetricsRepository",
    "SqliteProviderKeyRepository",
    "SqliteQuotaRepository",
    "SqliteStorageBackend",
    "SqliteUnitOfWork",
]


_TRANSLATABLE_ERRORS: tuple[type[Exception], ...] = (
    StorageError,
    SQLAlchemyError,
    sqlite3.Error,
    TimeoutError,
    OSError,
)


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)


def _parse_dt(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _translate_sqlite_error(exc: Exception, operation: str) -> StorageError:
    """Translate SQLAlchemy/SQLite exceptions into safe, diagnostic StorageError."""
    if isinstance(exc, StorageError):
        return exc
    if isinstance(exc, IntegrityError):
        return StorageIntegrityError(f"Storage integrity error during {operation}.")
    if isinstance(exc, (OperationalError, TimeoutError, sqlite3.Error)):
        return StorageUnavailableError(
            f"SQLite unavailable during {operation}: {type(exc).__name__}",
            retryable=True,
        )
    if isinstance(exc, SQLAlchemyError):
        return StorageUnavailableError(
            f"Database error during {operation}: {type(exc).__name__}",
            retryable=False,
        )
    return StorageUnavailableError(
        f"Unexpected storage error during {operation}: {type(exc).__name__}",
        retryable=False,
    )


async def _advance_revision_on(
    conn: AsyncConnection,
    *,
    expected_revision: int,
    ts: str,
) -> int:
    """Check and increment the singleton deployment revision on ``conn``.

    Shared by every administrative repository so configuration changes and
    provider-key lifecycle mutations participate in one revision stream.
    """
    stmt = (
        config_revisions_table.update()
        .where(
            config_revisions_table.c.id == 1,
            config_revisions_table.c.revision == expected_revision,
        )
        .values(revision=expected_revision + 1, updated_at=ts)
        .returning(config_revisions_table.c.revision)
    )
    res = await conn.execute(stmt)
    new_rev = res.scalar_one_or_none()
    if new_rev is None:
        cur_res = await conn.execute(
            sa.select(config_revisions_table.c.revision).where(config_revisions_table.c.id == 1)
        )
        actual = cur_res.scalar_one_or_none()
        raise RevisionConflictError(
            expected_revision=expected_revision,
            actual_revision=int(actual) if actual is not None else None,
        )
    return int(new_rev)


class SqliteManagedConfigRepository:
    """SQLite implementation of :class:`ManagedConfigRepository`."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        connection: AsyncConnection | None = None,
    ) -> None:
        self._engine = engine
        self._connection = connection

    async def _run_read(self, fn: Callable[[AsyncConnection], Any], operation: str) -> Any:
        try:
            if self._connection is not None:
                return await fn(self._connection)
            async with self._engine.connect() as conn:
                return await fn(conn)
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, operation) from exc

    async def _run_write(self, fn: Callable[[AsyncConnection], Any], operation: str) -> Any:
        try:
            if self._connection is not None:
                return await fn(self._connection)
            async with self._engine.begin() as conn:
                return await fn(conn)
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, operation) from exc

    async def current_revision(self) -> int:
        async def _op(conn: AsyncConnection) -> int:
            res = await conn.execute(
                sa.select(config_revisions_table.c.revision).where(config_revisions_table.c.id == 1)
            )
            value = res.scalar_one_or_none()
            return int(value) if value is not None else 0

        return int(await self._run_read(_op, "current_revision"))

    async def advance_revision(
        self,
        *,
        expected_revision: int,
        updated_at: datetime | None = None,
    ) -> int:
        ts = _utc_now(updated_at).isoformat()

        async def _op(conn: AsyncConnection) -> int:
            return await _advance_revision_on(conn, expected_revision=expected_revision, ts=ts)

        return int(await self._run_write(_op, "advance_revision"))

    async def get(self, resource_type: str, resource_key: str) -> ManagedConfigRecord | None:
        async def _op(conn: AsyncConnection) -> ManagedConfigRecord | None:
            res = await conn.execute(
                sa.select(managed_configs_table).where(
                    managed_configs_table.c.resource_type == resource_type,
                    managed_configs_table.c.resource_key == resource_key,
                )
            )
            row = res.mappings().one_or_none()
            return _to_managed_config_record(row) if row is not None else None

        result: ManagedConfigRecord | None = await self._run_read(_op, "get_managed_config")
        return result

    async def list_all(self, *, resource_type: str | None = None) -> list[ManagedConfigRecord]:
        async def _op(conn: AsyncConnection) -> list[ManagedConfigRecord]:
            stmt = sa.select(managed_configs_table).order_by(
                managed_configs_table.c.resource_type,
                managed_configs_table.c.resource_key,
            )
            if resource_type is not None:
                stmt = stmt.where(managed_configs_table.c.resource_type == resource_type)
            res = await conn.execute(stmt)
            return [_to_managed_config_record(r) for r in res.mappings()]

        result: list[ManagedConfigRecord] = await self._run_read(_op, "list_managed_configs")
        return result

    async def upsert(
        self,
        *,
        resource_type: str,
        resource_key: str,
        value: Mapping[str, Any],
        expected_revision: int,
        now: datetime | None = None,
    ) -> ManagedConfigRecord:
        ts_dt = _utc_now(now)
        ts = ts_dt.isoformat()
        payload = dict(value)

        async def _op(conn: AsyncConnection) -> ManagedConfigRecord:
            new_rev = await _advance_revision_on(conn, expected_revision=expected_revision, ts=ts)
            stmt = sqlite_insert(managed_configs_table).values(
                resource_type=resource_type,
                resource_key=resource_key,
                value=payload,
                revision=new_rev,
                created_at=ts,
                updated_at=ts,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["resource_type", "resource_key"],
                set_={
                    "value": payload,
                    "revision": new_rev,
                    "updated_at": ts,
                },
            )
            await conn.execute(stmt)
            res = await conn.execute(
                sa.select(managed_configs_table).where(
                    managed_configs_table.c.resource_type == resource_type,
                    managed_configs_table.c.resource_key == resource_key,
                )
            )
            row = res.mappings().one()
            return _to_managed_config_record(row)

        result: ManagedConfigRecord = await self._run_write(_op, "upsert_managed_config")
        return result

    async def delete(
        self,
        *,
        resource_type: str,
        resource_key: str,
        expected_revision: int,
        now: datetime | None = None,
    ) -> int:
        ts = _utc_now(now).isoformat()

        async def _op(conn: AsyncConnection) -> int:
            new_rev = await _advance_revision_on(conn, expected_revision=expected_revision, ts=ts)
            res = await conn.execute(
                managed_configs_table.delete().where(
                    managed_configs_table.c.resource_type == resource_type,
                    managed_configs_table.c.resource_key == resource_key,
                )
            )
            if res.rowcount == 0:
                raise RecordNotFoundError("managed_config", f"{resource_type}:{resource_key}")
            return new_rev

        return int(await self._run_write(_op, "delete_managed_config"))

    async def upsert_many(
        self,
        *,
        records: Sequence[tuple[str, str, Mapping[str, Any]]],
        expected_revision: int,
        now: datetime | None = None,
    ) -> list[ManagedConfigRecord]:
        ts_dt = _utc_now(now)
        ts = ts_dt.isoformat()
        prepared = [(rtype, rkey, dict(value)) for rtype, rkey, value in records]

        async def _op(conn: AsyncConnection) -> list[ManagedConfigRecord]:
            new_rev = await _advance_revision_on(conn, expected_revision=expected_revision, ts=ts)
            results: list[ManagedConfigRecord] = []
            for resource_type, resource_key, payload in prepared:
                stmt = sqlite_insert(managed_configs_table).values(
                    resource_type=resource_type,
                    resource_key=resource_key,
                    value=payload,
                    revision=new_rev,
                    created_at=ts,
                    updated_at=ts,
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=["resource_type", "resource_key"],
                    set_={
                        "value": payload,
                        "revision": new_rev,
                        "updated_at": ts,
                    },
                )
                await conn.execute(stmt)
                res = await conn.execute(
                    sa.select(managed_configs_table).where(
                        managed_configs_table.c.resource_type == resource_type,
                        managed_configs_table.c.resource_key == resource_key,
                    )
                )
                results.append(_to_managed_config_record(res.mappings().one()))
            return results

        result: list[ManagedConfigRecord] = await self._run_write(_op, "upsert_managed_configs")
        return result


def _to_managed_config_record(row: sa.RowMapping) -> ManagedConfigRecord:
    return ManagedConfigRecord(
        resource_type=str(row["resource_type"]),
        resource_key=str(row["resource_key"]),
        value=dict(row["value"]),
        revision=int(row["revision"]),
        created_at=_parse_dt(row["created_at"]),
        updated_at=_parse_dt(row["updated_at"]),
    )


class SqliteProviderKeyRepository:
    """SQLite implementation of :class:`ProviderKeyRepository`."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        connection: AsyncConnection | None = None,
    ) -> None:
        self._engine = engine
        self._connection = connection

    async def _run_read(self, fn: Callable[[AsyncConnection], Any], operation: str) -> Any:
        try:
            if self._connection is not None:
                return await fn(self._connection)
            async with self._engine.connect() as conn:
                return await fn(conn)
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, operation) from exc

    async def _run_write(self, fn: Callable[[AsyncConnection], Any], operation: str) -> Any:
        try:
            if self._connection is not None:
                return await fn(self._connection)
            async with self._engine.begin() as conn:
                return await fn(conn)
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, operation) from exc

    async def get_envelope(self, provider: str, alias: str) -> ProviderKeyEnvelopeRecord | None:
        async def _op(conn: AsyncConnection) -> ProviderKeyEnvelopeRecord | None:
            res = await conn.execute(
                sa.select(provider_key_envelopes_table).where(
                    provider_key_envelopes_table.c.provider == provider,
                    provider_key_envelopes_table.c.alias == alias,
                )
            )
            row = res.mappings().one_or_none()
            return _to_key_envelope(row) if row is not None else None

        result: ProviderKeyEnvelopeRecord | None = await self._run_read(_op, "get_key_envelope")
        return result

    async def get_metadata(self, provider: str, alias: str) -> ProviderKeyMetadata | None:
        async def _op(conn: AsyncConnection) -> ProviderKeyMetadata | None:
            res = await conn.execute(
                sa.select(*_KEY_METADATA_COLUMNS).where(
                    provider_key_envelopes_table.c.provider == provider,
                    provider_key_envelopes_table.c.alias == alias,
                )
            )
            row = res.mappings().one_or_none()
            return _to_key_metadata(row) if row is not None else None

        result: ProviderKeyMetadata | None = await self._run_read(_op, "get_key_metadata")
        return result

    async def list_metadata(
        self,
        *,
        provider: str | None = None,
        enabled_only: bool = False,
    ) -> list[ProviderKeyMetadata]:
        async def _op(conn: AsyncConnection) -> list[ProviderKeyMetadata]:
            stmt = sa.select(*_KEY_METADATA_COLUMNS).order_by(
                provider_key_envelopes_table.c.provider,
                provider_key_envelopes_table.c.alias,
            )
            if provider is not None:
                stmt = stmt.where(provider_key_envelopes_table.c.provider == provider)
            if enabled_only:
                stmt = stmt.where(provider_key_envelopes_table.c.enabled.is_(True))
            res = await conn.execute(stmt)
            return [_to_key_metadata(r) for r in res.mappings()]

        result: list[ProviderKeyMetadata] = await self._run_read(_op, "list_key_metadata")
        return result

    async def list_envelopes_by_key_version(
        self, key_version_id: str
    ) -> list[ProviderKeyEnvelopeRecord]:
        async def _op(conn: AsyncConnection) -> list[ProviderKeyEnvelopeRecord]:
            res = await conn.execute(
                sa.select(provider_key_envelopes_table)
                .where(provider_key_envelopes_table.c.key_version_id == key_version_id)
                .order_by(
                    provider_key_envelopes_table.c.provider,
                    provider_key_envelopes_table.c.alias,
                )
            )
            return [_to_key_envelope(r) for r in res.mappings()]

        result: list[ProviderKeyEnvelopeRecord] = await self._run_read(
            _op, "list_envelopes_by_key_version"
        )
        return result

    async def count_by_key_version(self, key_version_id: str) -> int:
        async def _op(conn: AsyncConnection) -> int:
            res = await conn.execute(
                sa.select(sa.func.count())
                .select_from(provider_key_envelopes_table)
                .where(provider_key_envelopes_table.c.key_version_id == key_version_id)
            )
            return int(res.scalar_one())

        return int(await self._run_read(_op, "count_by_key_version"))

    async def create_envelope(
        self,
        *,
        provider: str,
        alias: str,
        schema_version: int,
        key_version_id: str,
        nonce: bytes,
        ciphertext: bytes,
        enabled: bool = True,
        expected_revision: int,
        now: datetime | None = None,
    ) -> ProviderKeyMetadata:
        ts = _utc_now(now).isoformat()

        async def _op(conn: AsyncConnection) -> ProviderKeyMetadata:
            new_rev = await _advance_revision_on(conn, expected_revision=expected_revision, ts=ts)
            try:
                res = await conn.execute(
                    provider_key_envelopes_table.insert()
                    .values(
                        provider=provider,
                        alias=alias,
                        schema_version=schema_version,
                        key_version_id=key_version_id,
                        nonce=nonce,
                        ciphertext=ciphertext,
                        enabled=enabled,
                        revision=new_rev,
                        created_at=ts,
                        updated_at=ts,
                    )
                    .returning(*_KEY_METADATA_COLUMNS)
                )
            except IntegrityError as exc:
                raise DuplicateRecordError("provider_key", f"{provider}/{alias}") from exc

            return _to_key_metadata(res.mappings().one())

        result: ProviderKeyMetadata = await self._run_write(_op, "create_key_envelope")
        return result

    async def update_envelope(
        self,
        *,
        provider: str,
        alias: str,
        schema_version: int,
        key_version_id: str,
        nonce: bytes,
        ciphertext: bytes,
        enabled: bool | None = None,
        expected_revision: int,
        now: datetime | None = None,
    ) -> ProviderKeyMetadata:
        ts_dt = _utc_now(now)
        ts = ts_dt.isoformat()

        async def _op(conn: AsyncConnection) -> ProviderKeyMetadata:
            new_rev = await _advance_revision_on(conn, expected_revision=expected_revision, ts=ts)
            values: dict[str, Any] = {
                "schema_version": schema_version,
                "key_version_id": key_version_id,
                "nonce": nonce,
                "ciphertext": ciphertext,
                "revision": new_rev,
                "updated_at": ts,
            }
            if enabled is not None:
                values["enabled"] = enabled
            res = await conn.execute(
                provider_key_envelopes_table.update()
                .where(
                    provider_key_envelopes_table.c.provider == provider,
                    provider_key_envelopes_table.c.alias == alias,
                )
                .values(**values)
                .returning(*_KEY_METADATA_COLUMNS)
            )
            row = res.mappings().one_or_none()
            if row is None:
                raise RecordNotFoundError("provider_key", f"{provider}/{alias}")
            return _to_key_metadata(row)

        result: ProviderKeyMetadata = await self._run_write(_op, "update_key_envelope")
        return result

    async def set_enabled(
        self,
        *,
        provider: str,
        alias: str,
        enabled: bool,
        expected_revision: int,
        now: datetime | None = None,
    ) -> ProviderKeyMetadata:
        ts_dt = _utc_now(now)
        ts = ts_dt.isoformat()

        async def _op(conn: AsyncConnection) -> ProviderKeyMetadata:
            new_rev = await _advance_revision_on(conn, expected_revision=expected_revision, ts=ts)
            res = await conn.execute(
                provider_key_envelopes_table.update()
                .where(
                    provider_key_envelopes_table.c.provider == provider,
                    provider_key_envelopes_table.c.alias == alias,
                )
                .values(enabled=enabled, revision=new_rev, updated_at=ts)
                .returning(*_KEY_METADATA_COLUMNS)
            )
            row = res.mappings().one_or_none()
            if row is None:
                raise RecordNotFoundError("provider_key", f"{provider}/{alias}")
            return _to_key_metadata(row)

        result: ProviderKeyMetadata = await self._run_write(_op, "set_key_enabled")
        return result

    async def delete_envelope(
        self,
        *,
        provider: str,
        alias: str,
        expected_revision: int,
        now: datetime | None = None,
    ) -> int:
        ts = _utc_now(now).isoformat()

        async def _op(conn: AsyncConnection) -> int:
            new_rev = await _advance_revision_on(conn, expected_revision=expected_revision, ts=ts)
            res = await conn.execute(
                provider_key_envelopes_table.delete().where(
                    provider_key_envelopes_table.c.provider == provider,
                    provider_key_envelopes_table.c.alias == alias,
                )
            )
            if res.rowcount == 0:
                raise RecordNotFoundError("provider_key", f"{provider}/{alias}")
            return new_rev

        return int(await self._run_write(_op, "delete_key_envelope"))

    async def reencrypt_envelopes(
        self,
        updates: Sequence[ReencryptedEnvelope],
        *,
        expected_revision: int,
        now: datetime | None = None,
    ) -> int:
        ts = _utc_now(now).isoformat()

        async def _op(conn: AsyncConnection) -> int:
            if not updates:
                res = await conn.execute(
                    sa.select(config_revisions_table.c.revision).where(
                        config_revisions_table.c.id == 1
                    )
                )
                actual = res.scalar_one_or_none()
                if actual != expected_revision:
                    raise RevisionConflictError(
                        expected_revision=expected_revision,
                        actual_revision=int(actual) if actual is not None else None,
                    )
                return int(actual)

            new_rev = await _advance_revision_on(conn, expected_revision=expected_revision, ts=ts)
            for item in updates:
                res = await conn.execute(
                    provider_key_envelopes_table.update()
                    .where(
                        provider_key_envelopes_table.c.provider == item.provider,
                        provider_key_envelopes_table.c.alias == item.alias,
                    )
                    .values(
                        schema_version=item.schema_version,
                        key_version_id=item.key_version_id,
                        nonce=item.nonce,
                        ciphertext=item.ciphertext,
                        revision=new_rev,
                        updated_at=ts,
                    )
                )
                if res.rowcount == 0:
                    raise RecordNotFoundError("provider_key", f"{item.provider}/{item.alias}")
            return new_rev

        return int(await self._run_write(_op, "reencrypt_key_envelopes"))


_KEY_METADATA_COLUMNS = (
    provider_key_envelopes_table.c.provider,
    provider_key_envelopes_table.c.alias,
    provider_key_envelopes_table.c.schema_version,
    provider_key_envelopes_table.c.key_version_id,
    provider_key_envelopes_table.c.enabled,
    provider_key_envelopes_table.c.revision,
    provider_key_envelopes_table.c.created_at,
    provider_key_envelopes_table.c.updated_at,
)


def _to_key_metadata(row: sa.RowMapping) -> ProviderKeyMetadata:
    return ProviderKeyMetadata(
        provider=str(row["provider"]),
        alias=str(row["alias"]),
        schema_version=int(row["schema_version"]),
        key_version_id=str(row["key_version_id"]),
        enabled=bool(row["enabled"]),
        revision=int(row["revision"]),
        created_at=_parse_dt(row["created_at"]),
        updated_at=_parse_dt(row["updated_at"]),
    )


def _to_key_envelope(row: sa.RowMapping) -> ProviderKeyEnvelopeRecord:
    return ProviderKeyEnvelopeRecord(
        provider=str(row["provider"]),
        alias=str(row["alias"]),
        schema_version=int(row["schema_version"]),
        key_version_id=str(row["key_version_id"]),
        nonce=bytes(row["nonce"]),
        ciphertext=bytes(row["ciphertext"]),
        enabled=bool(row["enabled"]),
        revision=int(row["revision"]),
        created_at=_parse_dt(row["created_at"]),
        updated_at=_parse_dt(row["updated_at"]),
    )


class SqliteAuditRepository:
    """Append-only SQLite implementation of :class:`AuditRepository`."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        connection: AsyncConnection | None = None,
    ) -> None:
        self._engine = engine
        self._connection = connection

    async def _run_read(self, fn: Callable[[AsyncConnection], Any], operation: str) -> Any:
        try:
            if self._connection is not None:
                return await fn(self._connection)
            async with self._engine.connect() as conn:
                return await fn(conn)
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, operation) from exc

    async def _run_write(self, fn: Callable[[AsyncConnection], Any], operation: str) -> Any:
        try:
            if self._connection is not None:
                return await fn(self._connection)
            async with self._engine.begin() as conn:
                return await fn(conn)
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, operation) from exc

    async def append(self, event: AuditEventInput) -> AuditEventRecord:
        ts_dt = _utc_now(event.occurred_at)
        ts = ts_dt.isoformat()

        async def _op(conn: AsyncConnection) -> AuditEventRecord:
            res = await conn.execute(
                audit_events_table.insert()
                .values(
                    occurred_at=ts,
                    actor=event.actor,
                    action=event.action,
                    resource_type=event.resource_type,
                    resource_id=event.resource_id,
                    outcome=event.outcome.value,
                    correlation_id=event.correlation_id,
                    revision=event.revision,
                    changed_fields=(
                        list(event.changed_fields) if event.changed_fields is not None else None
                    ),
                    key_version_id=event.key_version_id,
                    reason_code=event.reason_code,
                )
                .returning(audit_events_table.c.id)
            )
            event_id = int(res.scalar_one())
            return AuditEventRecord(
                id=event_id,
                occurred_at=ts_dt,
                actor=event.actor,
                action=event.action,
                resource_type=event.resource_type,
                resource_id=event.resource_id,
                outcome=event.outcome,
                correlation_id=event.correlation_id,
                revision=event.revision,
                changed_fields=event.changed_fields,
                key_version_id=event.key_version_id,
                reason_code=event.reason_code,
            )

        result: AuditEventRecord = await self._run_write(_op, "append_audit_event")
        return result

    async def list_events(self, query: AuditQuery | None = None) -> list[AuditEventRecord]:
        q = query or AuditQuery()

        async def _op(conn: AsyncConnection) -> list[AuditEventRecord]:
            stmt = (
                sa.select(audit_events_table)
                .where(*_audit_filters(q))
                .order_by(audit_events_table.c.occurred_at.desc(), audit_events_table.c.id.desc())
                .limit(q.limit)
                .offset(q.offset)
            )
            res = await conn.execute(stmt)
            return [_to_audit_record(r) for r in res.mappings()]

        result: list[AuditEventRecord] = await self._run_read(_op, "list_audit_events")
        return result

    async def count_events(self, query: AuditQuery | None = None) -> int:
        q = query or AuditQuery()

        async def _op(conn: AsyncConnection) -> int:
            stmt = (
                sa.select(sa.func.count()).select_from(audit_events_table).where(*_audit_filters(q))
            )
            res = await conn.execute(stmt)
            return int(res.scalar_one())

        return int(await self._run_read(_op, "count_audit_events"))

    async def prune_older_than(self, cutoff: datetime) -> int:
        cutoff_iso = _utc_now(cutoff).isoformat()

        async def _op(conn: AsyncConnection) -> int:
            res = await conn.execute(
                audit_events_table.delete().where(audit_events_table.c.occurred_at < cutoff_iso)
            )
            return int(res.rowcount)

        return int(await self._run_write(_op, "prune_audit_events"))


def _audit_filters(query: AuditQuery) -> list[Any]:
    filters: list[Any] = []
    if query.resource_type is not None:
        filters.append(audit_events_table.c.resource_type == query.resource_type)
    if query.resource_id is not None:
        filters.append(audit_events_table.c.resource_id == query.resource_id)
    if query.actor is not None:
        filters.append(audit_events_table.c.actor == query.actor)
    if query.action is not None:
        filters.append(audit_events_table.c.action == query.action)
    if query.outcome is not None:
        filters.append(audit_events_table.c.outcome == query.outcome.value)
    if query.since is not None:
        filters.append(audit_events_table.c.occurred_at >= _utc_now(query.since).isoformat())
    if query.until is not None:
        filters.append(audit_events_table.c.occurred_at <= _utc_now(query.until).isoformat())
    return filters


def _to_audit_record(row: sa.RowMapping) -> AuditEventRecord:
    changed_raw = row["changed_fields"]
    return AuditEventRecord(
        id=int(row["id"]),
        occurred_at=_parse_dt(row["occurred_at"]),
        actor=str(row["actor"]),
        action=str(row["action"]),
        resource_type=str(row["resource_type"]),
        resource_id=str(row["resource_id"]),
        outcome=AuditOutcome(str(row["outcome"])),
        correlation_id=str(row["correlation_id"]),
        revision=int(row["revision"]) if row["revision"] is not None else None,
        changed_fields=(
            tuple(str(item) for item in changed_raw) if changed_raw is not None else None
        ),
        key_version_id=str(row["key_version_id"]) if row["key_version_id"] is not None else None,
        reason_code=str(row["reason_code"]) if row["reason_code"] is not None else None,
    )


class SqliteQuotaRepository:
    """Adapts :class:`QuotaStateStore` behind :class:`QuotaRepository`."""

    def __init__(
        self,
        store: QuotaStateStore,
        *,
        connection: AsyncConnection | None = None,
    ) -> None:
        self._store = store
        self._connection = connection

    async def load_windows(self) -> list[dict[str, Any]]:
        return await self._store.load_windows(connection=self._connection)

    async def load_cooldowns(self) -> list[dict[str, Any]]:
        return await self._store.load_cooldowns(connection=self._connection)

    async def load_model_status(self) -> list[dict[str, Any]]:
        return await self._store.load_model_status(connection=self._connection)

    async def load_key_state(self) -> list[dict[str, Any]]:
        return await self._store.load_key_state(connection=self._connection)

    async def save_windows(self, rows: Sequence[Mapping[str, Any]]) -> None:
        await self._store.save_windows(rows, connection=self._connection)

    async def save_cooldown(self, row: Mapping[str, Any]) -> None:
        await self._store.save_cooldown(row, connection=self._connection)

    async def save_model_status(self, row: Mapping[str, Any]) -> None:
        await self._store.save_model_status(row, connection=self._connection)

    async def save_key_state(self, rows: Sequence[Mapping[str, Any]]) -> None:
        await self._store.save_key_state(rows, connection=self._connection)


class SqliteMetricsRepository:
    """Adapts :class:`TelemetryStore` behind :class:`MetricsRepository`."""

    def __init__(
        self,
        store: TelemetryStore,
        *,
        connection: AsyncConnection | None = None,
    ) -> None:
        self._store = store
        self._connection = connection

    async def _call(self, operation: str, fn: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await fn()
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, operation) from exc

    async def write_observation(
        self, obs: Observation, aggregate_row: dict[str, Any] | None
    ) -> None:
        await self._call(
            "write_observation",
            lambda: self._store.write_observation(obs, aggregate_row, connection=self._connection),
        )

    async def record_observation(self, obs: Observation) -> None:
        await self._call(
            "record_observation",
            lambda: self._store.record_observation(obs, connection=self._connection),
        )

    async def upsert_aggregate(self, row: dict[str, Any]) -> None:
        await self._call(
            "upsert_aggregate",
            lambda: self._store.upsert_aggregate(row, connection=self._connection),
        )

    async def load_aggregates(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = await self._call(
            "load_aggregates",
            lambda: self._store.load_aggregates(connection=self._connection),
        )
        return rows

    async def prune_observations(self) -> int:
        deleted: int = await self._call(
            "prune_observations",
            lambda: self._store.prune_observations(connection=self._connection),
        )
        return deleted

    async def list_model_aggregates(self) -> list[ModelMetricsAggregate]:
        try:
            return await self._store.list_model_aggregates(connection=self._connection)
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, "list_model_aggregates") from exc

    async def summarize_observations(self, *, since: datetime | None = None) -> ObservationSummary:
        try:
            return await self._store.summarize_observations(
                since=since, connection=self._connection
            )
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, "summarize_observations") from exc

    async def summarize_window(
        self, window: str, *, now: datetime | None = None
    ) -> WindowedStatsSummary:
        try:
            return await self._store.summarize_window(window, now=now, connection=self._connection)
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, "summarize_window") from exc

    async def list_decisions(self, query: DecisionQuery) -> tuple[list[DecisionSummaryRecord], int]:
        try:
            return await self._store.list_decisions(query, connection=self._connection)
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, "list_decisions") from exc

    async def get_decision(self, decision_id: int) -> DecisionDetailRecord | None:
        try:
            return await self._store.get_decision(decision_id, connection=self._connection)
        except _TRANSLATABLE_ERRORS as exc:
            raise _translate_sqlite_error(exc, "get_decision") from exc


class SqliteUnitOfWork:
    """Atomic SQLite transaction scope sharing one :class:`AsyncConnection`."""

    def __init__(
        self,
        engine: AsyncEngine,
        connection: AsyncConnection,
        quota_store: QuotaStateStore,
        telemetry_store: TelemetryStore,
    ) -> None:
        self.configs = SqliteManagedConfigRepository(engine, connection=connection)
        self.keys = SqliteProviderKeyRepository(engine, connection=connection)
        self.audit = SqliteAuditRepository(engine, connection=connection)
        self.quotas = SqliteQuotaRepository(quota_store, connection=connection)
        self.metrics = SqliteMetricsRepository(telemetry_store, connection=connection)


class SqliteStorageBackend:
    """SQLite implementation of :class:`free_router.storage.StorageBackend`."""

    backend_name: str = "sqlite"

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        telemetry_retention_days: int = 30,
        telemetry_max_observations: int = 10_000,
    ) -> None:
        self._engine = engine
        self._quota_store = QuotaStateStore(engine)
        self._telemetry_store = TelemetryStore(
            engine,
            retention_days=telemetry_retention_days,
            max_observations=telemetry_max_observations,
        )
        self.configs = SqliteManagedConfigRepository(engine)
        self.keys = SqliteProviderKeyRepository(engine)
        self.audit = SqliteAuditRepository(engine)
        self.quotas = SqliteQuotaRepository(self._quota_store)
        self.metrics = SqliteMetricsRepository(self._telemetry_store)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[SqliteUnitOfWork]:
        """Open one atomic SQLite transaction across all repositories."""
        try:
            async with self._engine.begin() as conn:
                yield SqliteUnitOfWork(
                    self._engine,
                    conn,
                    self._quota_store,
                    self._telemetry_store,
                )
        except StorageError:
            raise
        except (SQLAlchemyError, sqlite3.Error, TimeoutError, OSError) as exc:
            raise _translate_sqlite_error(exc, "transaction") from exc

    async def health_check(self) -> StorageHealth:
        """Verify SQLite connectivity, WAL mode, and Alembic schema currency."""
        started = time.perf_counter()
        expected_revision = head_revision()
        try:
            async with self._engine.connect() as conn:
                await conn.exec_driver_sql("SELECT 1;")
                mode_raw = (await conn.exec_driver_sql("PRAGMA journal_mode;")).scalar()
                wal_mode = str(mode_raw).lower() if mode_raw is not None else None
                rev_res = await conn.exec_driver_sql("SELECT version_num FROM alembic_version;")
                schema_revision = rev_res.scalar_one_or_none()
        except Exception as exc:
            latency_ms = round((time.perf_counter() - started) * 1000, 3)
            return StorageHealth(
                backend=self.backend_name,
                healthy=False,
                latency_ms=latency_ms,
                error_code="storage_unavailable",
                detail=f"SQLite health check failed: {type(exc).__name__}",
            )

        latency_ms = round((time.perf_counter() - started) * 1000, 3)
        schema_revision_str = str(schema_revision) if schema_revision is not None else None
        wal_ok = wal_mode == "wal"
        schema_ok = schema_revision_str == expected_revision
        diagnostics: dict[str, str | int | bool | None] = {
            "wal_mode": wal_mode,
            "journal_mode_ok": wal_ok,
            "expected_schema_revision": expected_revision,
            "schema_revision_ok": schema_ok,
        }
        if not wal_ok:
            return StorageHealth(
                backend=self.backend_name,
                healthy=False,
                schema_revision=schema_revision_str,
                latency_ms=latency_ms,
                diagnostics=diagnostics,
                error_code="wal_mode_inactive",
                detail=f"SQLite journal_mode is '{wal_mode}', expected 'wal'.",
            )
        if not schema_ok:
            return StorageHealth(
                backend=self.backend_name,
                healthy=False,
                schema_revision=schema_revision_str,
                latency_ms=latency_ms,
                diagnostics=diagnostics,
                error_code="schema_revision_mismatch",
                detail=(
                    "SQLite schema revision is "
                    f"'{schema_revision_str}', expected '{expected_revision}'."
                ),
            )

        return StorageHealth(
            backend=self.backend_name,
            healthy=True,
            schema_revision=schema_revision_str,
            latency_ms=latency_ms,
            diagnostics=diagnostics,
        )
