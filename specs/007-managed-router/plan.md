# Implementation Plan: M6 Managed Router

**Feature ID:** `007-managed-router`
**Companion documents:** `spec.md` (behavioral contract), `tasks.md` (batch
breakdown)
**Planning issue:** #40
**Design ADRs:** ADR-0014 (SQLite and storage boundary), ADR-0015 (encrypted
provider-key storage and rotation)

## Technical Approach

Keep the existing router and SQLite database as the single-process service
foundation. Add management through an authenticated FastAPI route group and a
service layer that uses the same validated configuration and persistence boundaries
as request dispatch. The Admin API must not reach into provider adapters or mutate
routing internals directly.

Implement in dependency order:

1. Define the `StorageBackend` protocol and its SQLite adapter, and add the managed
   configuration, provider-key and audit schema behind it.
2. Add runtime secret configuration, application-layer AES-256-GCM encryption, the
   versioned key ring, key resolution and rotation before any key material is
   persisted.
3. Add the Admin API bearer-authentication dependency and error envelope; prove every
   `/admin/v1/` route is protected before adding mutation routes.
4. Add provider/model/policy/quota management, status, health, and aggregate
   statistics using the storage and service boundaries.
5. Add transactional configuration revisions, atomic snapshot publication, and audit
   events to administrative operations.
6. Update container configuration and persistent-volume documentation, then verify
   startup, migration, restore, rotation and recovery workflows.

The Web UI is a later milestone and will call these HTTP contracts. The API contract
is therefore the only administrative entry point and owns validation, authorization
and audit behavior.

## Runtime Configuration Model

Startup loads environment and `config.yaml` defaults, applies migrations, then reads
managed records from SQLite. Managed records override defaults for the same resource;
unmanaged resources keep their default value. The resulting configuration is
validated and built into an immutable snapshot that the router reads.

An administrative mutation performs four steps in order:

1. Validate the request against the same rules used at startup, including capability
   provenance and routing ranges.
2. Build the candidate snapshot without mutating live state.
3. Persist the change and its audit record in one transaction, guarded by the
   configuration revision supplied by the client.
4. Publish the candidate snapshot with a single reference swap.

The next request reads the new snapshot. Requests already in flight keep the snapshot
they started with. A stale revision returns `409` and changes nothing. A validation,
persistence or build failure leaves both the stored state and the active snapshot
unchanged. A restart re-reads committed state.

Configuration revisions are monotonic per deployment. The Admin API accepts the
revision the client is updating (for example an `If-Match` header or a revision field)
and rejects a write based on an older revision.

## Secret Storage and Resolution

Provider keys are encrypted before persistence with AES-256-GCM via the maintained
`cryptography` package. The envelope is versioned and self-describing: schema
version, alias, provider, key-version id, nonce, ciphertext with tag, and timestamps.
The authenticated data binds the schema version, alias, provider and key-version id,
so a record cannot be transplanted onto another credential.

The key ring is supplied at runtime from environment variables or a mounted secret:
one active version for new writes plus any retained versions for decryption. It is
independent of the Admin API bearer credential and is never stored in the database,
image or repository.

Provider-key reads return the alias and metadata only. The submit path accepts
plaintext once, encrypts it, persists the envelope and returns the alias. The key
manager resolves the selected alias to a managed record and decrypts it on demand for
the dispatch; plaintext is not cached across requests and is not written to logs,
audit records, error bodies or traces.

Managed records are authoritative for their aliases. Environment-supplied keys remain
available for aliases with no managed record; there is no silent import at startup.
A managed record that is disabled or cannot be decrypted is unusable and does not
fall back to an environment key of the same alias.

Rotation rewrites records from an older key version to the active version, verifies
each rewritten record, and only then permits the old version to be retired. A missing
or malformed key version fails closed and leaves ciphertext intact.

## Components Affected

- `src/free_router/api/` — `/admin/v1/` routes, authentication dependency, shared
  error envelope. `/health` remains separate and unauthenticated.
- `src/free_router/core/config.py` — managed-configuration loading, precedence,
  revision handling and snapshot construction.
- `src/free_router/core/` — audit service and configuration snapshot boundary.
- `src/free_router/keys/manager.py` — credential resolution against managed records
  and environment slots, with no silent fallback.
- `src/free_router/db/` and Alembic migrations — storage boundary, managed
  configuration, provider-key envelopes and audit events.
- `src/free_router/quota/` — quota and cooldown state read and written through the
  storage boundary.
- `src/free_router/telemetry/` — aggregate statistics read models for the Admin API.
- `Dockerfile`, `docker-compose.yml`, and deployment documentation — persistent
  volume, mounted secrets and loopback host publish.
- Tests for authentication, storage protocols, encryption, rotation, runtime
  application, audit privacy, persistence and unchanged routing invariants.

## Interfaces

- Admin routes are versioned under `/admin/v1/` and require bearer authentication.
  #29 has been aligned with this path.
- Provider key create/rotate endpoints accept a plaintext key once; list/read
  endpoints return alias and metadata only.
- Admin service functions accept validated domain inputs and return domain results;
  repository methods own persistence and transactions.
- Admin services depend on `StorageBackend`, not on SQLite, `aiosqlite` or SQLAlchemy
  directly. SQLite is the only registered backend in M6.
- The router consumes an immutable configuration snapshot; a mutation publishes a new
  snapshot rather than editing live objects.
- The request plane continues to consume the router's existing provider, model,
  quota, cooldown and routing interfaces.
- No Web UI or persistence client may bypass the Admin API for administrative
  behavior.

## Data / Persistence Changes

SQLite remains the selected store (ADR-0014). New schema is versioned with Alembic.
All new managed state is reached through the storage boundary.

- **Managed configuration** records carry a resource type, stable key, validated
  value, monotonic revision, and timestamps. Updates replace a record transactionally
  and return `409` on a stale revision.
- **Provider-key envelopes** carry a stable alias, provider identity, schema version,
  key-version id, nonce, authenticated ciphertext, enabled/disabled state, and
  timestamps. They never contain plaintext.
- **Audit events** carry UTC timestamp, actor, action, resource type and stable ID,
  outcome, correlation ID, and content-free metadata. The repository exposes append
  and list only; retention pruning is the sole delete path and removes rows older
  than the configured window (default 90 days).
- **Statistics** are read from the existing telemetry and quota aggregates through
  the storage boundary; no new content-bearing table is introduced.

Alembic revisions are applied at startup before readiness. A failed migration
preserves the prior database and prevents readiness.

## External Integrations

No external persistence service is required. Provider APIs remain accessed only
through existing adapters. Admin authentication and encryption use runtime secrets
supplied by the operator; no hosted identity service, HSM or KMS is introduced.

## Error Handling

Authentication is checked before route logic. Validation and conflict errors map to
safe stable codes; a stale configuration revision returns `409`, invalid input returns
`422`, missing resources return `404`, and unavailable administrative state returns
`503`. Repository, migration and encryption failures fail closed, are logged without
secret values, and prevent readiness when persisted state cannot be safely
interpreted.

An audit insert failure rolls back the administrative mutation. A decryption failure
makes the affected alias unusable and follows the existing dispatch error and fallback
rules; it never falls back to a different secret. A retention failure is logged and
never blocks request serving.

## Testing Strategy

### Batch 1 — storage boundary and schema

- Protocol conformance: the SQLite backend satisfies `StorageBackend`; Admin services
  depend on the protocol rather than concrete SQL.
- Transaction rollback and revision-conflict behavior.
- Migration from the M5 schema and failed-migration preservation.
- Existing quota, telemetry and routing tests unchanged.

### Batch 2 — encrypted key storage and rotation

- AES-256-GCM round trip; ciphertext, nonce and AAD tampering fail closed.
- Wrong key version, wrong alias/provider AAD, and missing key fail closed without
  modifying the record.
- Rotation with overlap, re-encryption, verification and retirement; removing a
  referenced version fails.
- Sentinel plaintext is absent from database rows, logs, audit records, error bodies
  and read responses; reads return alias and metadata only.
- Dispatch decrypts on demand; disabled or undecryptable managed keys do not fall back
  to the environment.
- `cryptography` dependency and licence checks pass in the container build.

### Batch 3 — authentication and read surface

- Every `/admin/v1/` route rejects absent and invalid credentials with `401`.
- Constant-time credential comparison is used by the auth boundary.
- `/health` remains available without a credential and is distinct from admin status.
- Authorized reads return alias-only key metadata and aggregate statistics with no
  request content.

### Batch 4 — mutations, runtime application and audit

- A weight change is used by the next `free` request without a restart; an in-flight
  request keeps its snapshot.
- A stale revision returns `409` and applies nothing.
- Managed records override defaults; environment keys remain for unmanaged aliases;
  no silent import or fallback.
- Successful and rejected mutations, failed authentication and decryption failures
  produce content-free audit or security records.
- Audit records cannot be updated or deleted through the API; retention prunes only
  expired rows.
- Capability provenance rules reject missing source on measured/published values and
  a source on assumed values.
- Routing regression cases pass for exact model, capability filtering, quota,
  cooldown, quality order and no paid fallback.

### Batch 5 — deployment and recovery

- Fresh container starts with environment configuration, mounted secrets and a
  persistent volume, without an external store.
- Migrations run before readiness; a failed migration preserves the database.
- Backup and restore cover both the database and the key ring; rotation and recovery
  are rehearsed in a disposable volume.
- `make check`, `make test-hermetic` and the container build/smoke workflow are green.

## Risks / Tradeoffs

- **Losing an encryption key makes existing ciphertext unrecoverable.** Key backup and
  restore procedures must be documented and rehearsed.
- **Environment-provided key rings are operationally simple for one operator** but
  require secure host or secret-manager handling.
- **SQLite remains appropriate for a single-node service.** Write contention or
  multi-process deployment may later justify reassessment, but neither is a
  demonstrated M6 requirement.
- **The storage boundary adds indirection.** A protocol shaped around one backend can
  leak SQLite assumptions; it should cover only the aggregates the Admin API needs.
- **Runtime snapshot publication is a new failure surface.** A bug could expose a
  partially built configuration; the candidate snapshot is built before commit and
  swapped once.
- **Dual key sources complicate precedence.** Managed records and environment slots
  must remain visibly separate, with no silent import or fallback.
- **Audit retention is weaker than cryptographic immutability.** Append-only policy
  and a single pruning path are the guarantee; a database administrator can still
  alter files directly.
- **Alias-only reads protect the secret but give the operator less visual
  confirmation.** The alias is the stable identifier; fingerprints are not part of M6.
- **The encryption dependency is new.** `cryptography` must be pinned, audited and
  present in the container image before the first key is persisted.

## Persistence Technology Evaluation

The roadmap names semantics, concurrency, operational simplicity, container
deployment, migration tooling, performance, backup/recovery and Admin API
compatibility as evaluation dimensions. The demonstrated M6 workload is one
operator, one service process, one container and local persistent state. Existing
usage already relies on SQLite WAL, async database access and Alembic.

| Candidate | Semantics and concurrency | Operations and container fit | Migrations / recovery | Admin API fit | Decision |
| --- | --- | --- | --- | --- | --- |
| SQLite (current) | ACID transactions; WAL supports concurrent readers and serialized writes appropriate to a single service process | Embedded file; no sidecar or network dependency | Existing Alembic path; volume backup and restore are direct, with the key ring backed up separately | Direct fit for managed configuration, key ciphertext, audit rows and statistics | **Choose and retain** |
| Redis | In-memory key/value with optional persistence; would add a separate service and operational failure mode for the current write volume | Requires a second container/service and coordinated backup | Different persistence/restore model; would require new migration conventions | Can serve transient state but no demonstrated need for a second store or Redis-specific semantics | **Do not require; deferred** |
| PostgreSQL | Strong transactional and concurrent-write semantics, useful for multiple processes or larger write concurrency | External service or extra container; more operational setup | Mature migration and backup tooling | Compatible, but exceeds demonstrated single-node need | **Do not introduce in M6** |

**Decision:** retain SQLite as the persistence technology for M6, behind the
`StorageBackend` boundary (ADR-0014). It meets the demonstrated semantic,
concurrency, container, migration, recovery and API requirements with the lowest
operational burden.

**Roadmap reconciliation:** the M6 deliverable says an external persistence
dependency is "selected and introduced based on demonstrated requirements". The
evaluation selects SQLite and demonstrates no need for an external service, so the
outcome is no external dependency. This is the selection, not an omission. The
decision is revisited only on measured evidence: sustained write contention,
multi-process operation, or recovery requirements SQLite cannot meet. Redis is
explicitly not a committed requirement.

## Architectural Decisions

- SQLite is retained as the only concrete backend, behind a `StorageBackend`
  protocol (ADR-0014).
- Provider keys use AES-256-GCM with a versioned envelope and runtime key ring
  (ADR-0015).
- Provider-key reads return alias and metadata only; plaintext is decrypted on demand
  for dispatch and never cached across requests.
- Managed configuration overrides environment and `config.yaml` values, is persisted
  with a monotonic revision, and is published as an atomic snapshot.
- Audit records are append-only for a default 90-day retention window; pruning is the
  only delete path.
- The Admin API is versioned under `/admin/v1/`; `/health` stays unauthenticated and
  separate.
- Audit and request statistics contain operational metadata only.
- Managed operation preserves the routing pipeline and its strict $0 invariant.

## Sequencing

| Batch | Issue | Scope |
| --- | --- | --- |
| 0 | #40 | Design, persistence evaluation, specification and ADRs |
| 1 | #30 | Storage boundary, managed schema and protocol tests |
| 2 | #28 | Encrypted key storage, key resolution and rotation |
| 3 | #29 | Admin authentication and read surface |
| 4 | #29 | Configuration mutations, runtime snapshots and audit |
| 5 | #27 close-out | Container, recovery and milestone verification |

The dependency order is boundary → encryption → auth → mutations → deployment. No
provider key is persisted before encryption and rotation exist, and no mutation
route is exposed before authentication is proven on the read surface.
