# ADR-0014: Managed State Stays on SQLite Behind an Explicit Storage Boundary

**Date:** 2026-12-11
**Status:** Proposed
**Driver:** Robert Gibb (Wan Toc)
**Related:** `specs/007-managed-router/spec.md` § Persistence decision, § Deployment;
`specs/007-managed-router/plan.md` § Persistence Technology Evaluation;
ADR-0004 (in-memory quota), ADR-0005 (persisted quota state)

## 1. Context

ROADMAP Milestone 6 lists "External persistence dependency selected and introduced
based on demonstrated requirements", and its persistence decision deliberately does
not commit to Redis. Issue #40 requires an evaluation across persistence semantics,
concurrency, operational simplicity, container deployment, migration tooling,
performance, backup/recovery and Admin API compatibility. Issue #30 asks for the
persistence layer to be abstracted behind a clean backend interface, with SQLite as
a concrete implementation. Epic #27 makes "Persistence layer is abstracted to
support pluggable backends" an exit criterion.

The existing service is a single-operator, single-container router. State already
lives in SQLite: quota and cooldown are persisted (ADR-0005), and M5 added telemetry
aggregates and observations through Alembic revision 0004. `db/engine.py` enforces
WAL, migrations are Alembic revisions applied at startup, and `docker-compose.yml`
uses a named volume and publishes only to the host's loopback interface.

M6 adds managed configuration, encrypted provider-key records and audit events. It
must decide whether those records go into the existing SQLite database, a new
external service, or a new local file format.

## 2. Decision

**M6 retains SQLite as the only concrete persistent backend, introduces an explicit
storage boundary for managed state, and introduces no external persistence service.**

1. Provider-key ciphertext, managed configuration, audit events and the Admin API's
   read models are stored in the existing SQLite database, in new Alembic revisions.
2. A storage boundary (a `StorageBackend` protocol with per-aggregate repository
   methods) is defined before any provider key is persisted. Services and Admin API
   routes depend on the protocol, not on SQLite, `aiosqlite` or SQLAlchemy directly.
3. SQLite is the only implementation registered in M6. Existing quota and telemetry
   persistence is adapted behind the boundary where the Admin API reads or writes
   it; its schema, transaction semantics and retention behaviour do not change.
4. The roadmap's "selected and introduced" deliverable is satisfied by the recorded
   evaluation: the demonstrated requirements select SQLite, and they do not
   demonstrate a need for an external service. This is not a roadmap amendment. The
   decision is revisited only on measured evidence: sustained write contention,
   multi-process operation, or recovery requirements SQLite cannot meet.
5. Redis is not a committed requirement. PostgreSQL is not introduced in M6. Either
   may become a concrete backend behind the same protocol if that evidence appears.
6. Migrations remain Alembic and are applied before readiness. Backups include both
   the database volume and the master key material; neither is sufficient alone.

## 3. Reasoning

**The demonstrated workload is one process, one operator and one container.** WAL
gives concurrent readers and serialized writes. Administrative mutations are
low-volume by nature; the measured requirement is not multi-writer concurrency. A
technology selected for a workload the project does not have is an unverified
dependency, not a design improvement.

**A second service would add failure modes, not capability.** Redis or PostgreSQL
would require a second container, a second backup and restore path, connection and
health management, and an operational runbook. None of that is justified by the
current traffic or state volume.

**The abstraction is the deliverable, not a second backend.** #30 and epic #27 ask
for a clean boundary so a future backend is possible. A protocol plus one tested
concrete implementation satisfies that without pretending to have validated a
backend the project does not run. Defining the boundary before key ciphertext is
written keeps a future migration from becoming a rewrite of security-critical code.

**One store keeps transactions honest.** Managed configuration, key ciphertext and
audit records change together (create key + audit, mutate configuration + audit). A
single ACID store makes those changes atomic without distributed transactions.

**The trade-off is stated rather than hidden.** SQLite serializes writes and assumes
a local volume. That is acceptable for the demonstrated deployment and is recorded
as the trigger for reconsideration, not as a claim that SQLite scales indefinitely.

## 4. Alternatives Considered

**Redis.** Rejected for M6 and deferred: it adds a second service, a different
persistence and recovery model, and no demonstrated requirement. The roadmap
explicitly does not treat Redis as committed; #40 repeats that.

**PostgreSQL.** Rejected for M6: mature concurrency and migration tooling, but it
exceeds the demonstrated single-node need and adds an external dependency before
there is evidence for it. It remains a candidate behind the same protocol.

**Direct SQL in Admin API handlers.** Rejected: couples HTTP routes to the schema,
duplicates transaction logic, and makes the #30 boundary impossible to test.

**Abstract with multiple backends now.** Rejected: no demonstrated requirement, and
two half-tested backends are worse than one tested backend plus a protocol.

**A new local file format or JSON state document.** Rejected: loses ACID
transactions, duplicates the migration mechanism, and risks partial writes.

**Defer the persistence choice until implementation.** Rejected: #40 requires a
recorded decision, and Batch 1 needs a schema for key records before Batch 2 can
encrypt anything.

**Move quota or telemetry to an external store in M6.** Rejected: no demonstrated
need, it expands the milestone, and it puts routing behaviour at risk for no
requirement.

## 5. Consequences

### Positive

- **No new runtime service.** The deployment remains one container plus one volume.
- **One backup and restore path.** Database and key material are backed up together.
- **Managed mutations are atomic with their audit records.**
- **The boundary makes a future backend possible** without committing to one now.
- **The roadmap's evaluation requirement is discharged with evidence**, not with an
  unrelated service added to match a phrase.

### Negative / Trade-offs

- **SQLite serializes writes** and assumes a local, single-writer volume. This is
  acceptable now and is not a multi-process design.
- **The boundary adds indirection.** Repository methods and protocol tests are new
  code, and a badly shaped protocol can leak SQLite assumptions.
- **Only one backend is exercised.** Pluggability is a contract, not a proven
  second implementation.
- **The abstraction can be premature.** The protocol should cover the aggregates the
  Admin API actually needs and grow only when a second caller appears.
- **Migration risk remains.** New tables and key records need the same startup and
  backup discipline as the existing schema.

## 6. Verification

Discharged when:

1. The persistence evaluation covers every roadmap dimension and records SQLite,
   Redis and PostgreSQL with an explicit outcome.
2. A `StorageBackend` protocol exists, the SQLite implementation satisfies it, and
   Admin API services depend on the protocol rather than concrete SQL.
3. Conformance tests run against the SQLite backend, including transaction rollback
   and conflict behaviour.
4. A restart with the same volume restores managed configuration, key ciphertext and
   audit history.
5. Backup and restore are exercised with both the database volume and the master key
   material.
6. Existing quota, cooldown, telemetry and routing tests pass unchanged.
7. `make check` and the container build/smoke workflow are green.
