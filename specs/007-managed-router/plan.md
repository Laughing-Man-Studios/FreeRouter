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

The same four steps, revision guard and publication apply to provider-key lifecycle
mutations (create, rotate, enable/disable, delete). Provider-key metadata (provider,
alias, enabled state and key-version id) is part of the snapshot; ciphertext is read
and decrypted on demand at dispatch and never cached in the snapshot.

The next request reads the new snapshot. Requests already in flight keep the snapshot
they started with. A stale revision returns `409` and changes nothing. A validation,
persistence or build failure leaves both the stored state and the active snapshot
unchanged. A restart re-reads committed state.

Deployment configuration revisions are monotonic per deployment and cover every
administrative mutation, including provider-key lifecycle changes. The Admin API
accepts the revision the client is updating (for example an `If-Match` header or a
revision field) and rejects a write based on an older revision. Key delete requires
the expected revision as well, so a delete cannot race a rotation or another edit.

## Secret Storage and Resolution

Provider keys are encrypted before persistence with AES-256-GCM via the maintained
`cryptography` package. A key is identified by `(provider, alias)`; the alias is
unique within its provider. The envelope is versioned and self-describing: schema
version, provider, alias, key-version id, nonce, ciphertext with tag, and timestamps.
The authenticated data binds the schema version, provider, alias and key-version id,
so a record cannot be transplanted onto another credential or provider.

The key ring is supplied at runtime from environment variables or a mounted secret:
one active version for new writes plus any retained versions for decryption. It is
independent of the Admin API bearer credential and is never stored in the database,
image or repository.

The environment form is `ROUTER_KEY_RING_ACTIVE` for the active key-version id and
`ROUTER_KEY_RING_<VERSION>` for each key, where the suffix is the id upper-cased and
the value is standard base64 for exactly 32 bytes. `ROUTER_KEY_RING_FILE` is the
alternative mounted-secret form and carries the same information as JSON:
`{"active": "v1", "keys": {"v1": "<base64 32-byte key>"}}`. The two forms are
mutually exclusive. Version ids are lowercase letters, digits and underscores.
Startup validates the configured ring; a persisted envelope referring to an
unconfigured version fails startup closed. The ring may be absent only while no
managed envelope exists.

Provider-key reads return the provider, alias and metadata only. The submit path
accepts plaintext once, encrypts it, persists the envelope and returns the provider
and alias. The key manager resolves the selected `(provider, alias)` to a managed
record and decrypts it on demand for the dispatch; plaintext is not cached across
requests and is not written to logs, audit records, error bodies or traces.

Managed records are authoritative for their `(provider, alias)`. Environment-supplied
keys remain available for pairs with no managed record; there is no silent import at
startup. A managed record that is disabled or cannot be decrypted is unusable and
does not fall back to an environment key of the same pair. Deleting a managed record
removes the override, so an existing environment key for that pair becomes usable
again; disabling the record is the way to keep it suppressed.

Rotation rewrites records from an older key version to the active version, verifies
each rewritten record, and only then permits the old version to be retired. A missing
or malformed key version fails closed and leaves ciphertext intact. A rotation run is
one transaction and advances the deployment revision once; it checks the caller's
expected revision before rewriting anything, and a stale revision aborts the run.

Batch 2 implements the secret store as an internal service layer only: no
`/admin/v1/` route is exposed and the service does not write audit events itself.
Batch 4 is the first caller, and it wraps each externally reachable key mutation and
its audit event in one unit of work. No administrative mutation route exists before
that wrapper, so the no-mutation-without-audit rule is never bypassed.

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
- Provider key routes are provider-scoped (`/admin/v1/providers/{provider}/keys` and
  `/admin/v1/providers/{provider}/keys/{alias}`). Create/rotate endpoints accept a
  plaintext key once; list/read endpoints return provider, alias and metadata only.
- Every mutating endpoint, including key disable and delete, accepts the deployment
  revision (`If-Match` or a revision field) and returns `409` on a stale write.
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
- **Provider-key envelopes** are keyed by `(provider, alias)` and carry schema
  version, key-version id, nonce, authenticated ciphertext, enabled/disabled state,
  the deployment revision of their last write, and timestamps. Lifecycle mutations
  check and advance the deployment revision atomically. They never contain plaintext.
- **Audit events** carry UTC timestamp, actor, action, resource type and stable ID,
  outcome, correlation ID, and a closed set of typed metadata (`revision`,
  `changed_fields`, `key_version_id`, `reason_code`); there is no free-form JSON
  column. The repository exposes append and list only; retention pruning is the sole
  delete path and removes rows older than the configured window (default 90 days).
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
- Transaction rollback and revision-conflict behavior across every repository,
  including config + audit + metrics writes in one unit of work and both write orders.
- Provider-key lifecycle mutations share the deployment revision; stale create,
  update, enable/disable and delete return conflict and roll back their revision bump.
- Provider-scoped key identity: the same alias under two providers coexists.
- Audit metadata is limited to the typed columns; no arbitrary JSON field exists.
- Boundary isolation: the abstract storage package does not load SQLAlchemy or
  aiosqlite, and storage/telemetry modules import cleanly in a fresh interpreter.
- Health check reports a stale Alembic schema revision or inactive WAL as unhealthy;
  audit queries cover every filter, event-time ordering, pagination and offset-aware
  `since` boundaries.
- Migration from the M5 schema and failed-migration preservation.
- Existing quota, telemetry and routing tests unchanged.

### Batch 2 — encrypted key storage and rotation

- Key-ring configuration from environment variables and the mounted JSON file,
  including malformed keys, a missing active version and an envelope referencing an
  unconfigured version, fails at startup without changing ciphertext.
- AES-256-GCM round trip; ciphertext, nonce and AAD tampering fail closed.
- Wrong key version, wrong alias/provider AAD, and missing key fail closed without
  modifying the record.
- Rotation with overlap, re-encryption, verification and retirement; removing a
  referenced version fails; a rotation run advances the deployment revision once and
  a stale rotation is rejected before any ciphertext changes.
- Sentinel plaintext is absent from database rows, logs, audit records, error bodies
  and read responses; reads return provider, alias and metadata only.
- Dispatch decrypts on demand; disabled or undecryptable managed keys do not fall back
  to the environment.
- `cryptography` dependency and licence checks pass in the container build.

### Batch 3 — authentication and read surface

- Every `/admin/v1/` route rejects absent and invalid credentials with `401`.
- Constant-time credential comparison is used by the auth boundary.
- `/health` remains available without a credential and is distinct from admin status.
- Authorized reads return provider-scoped key metadata and aggregate statistics with
  no request content; key routes carry the provider.

### Batch 4 — mutations, runtime application and audit

- A weight change is used by the next `free` request without a restart; an in-flight
  request keeps its snapshot.
- A stale revision returns `409` and applies nothing, for configuration and
  provider-key mutations alike, including key disable and delete.
- Managed records override defaults; environment keys remain for unmanaged
  `(provider, alias)` pairs; no silent import or fallback; deleting a managed key
  restores any environment key for that pair.
- Provider-key metadata is in the published snapshot; a request in flight keeps its
  snapshot while ciphertext is decrypted on demand and never cached.
- Successful and rejected mutations, failed authentication and decryption failures
  produce content-free audit or security records carrying only the typed metadata
  fields.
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
- Provider keys are identified by `(provider, alias)`; the alias is unique within its
  provider. Reads return provider, alias and metadata only; plaintext is decrypted on
  demand for dispatch and never cached across requests.
- Every administrative mutation, including provider-key lifecycle changes, checks and
  advances one monotonic deployment revision and is published as an atomic snapshot;
  stale writes return `409`.
- Managed configuration overrides environment and `config.yaml` values; environment
  keys remain for unmanaged pairs; no silent import; deleting a managed record removes
  the override and restores any environment key for that pair.
- Audit records are append-only for a default 90-day retention window; pruning is the
  only delete path. Audit metadata is a closed set of typed fields, never free-form
  JSON.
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
