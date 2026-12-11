# M6: Managed Router

**Feature ID:** `007-managed-router`
**Milestone:** M6 — Managed Router (Issue #27, milestone #7)
**Planning issue:** #40
**Design ADRs:** ADR-0014 (SQLite and storage boundary), ADR-0015 (encrypted
provider-key storage and rotation)

## Purpose

Make the existing single-user router operable as a managed service through an
authenticated Admin API, without changing its OpenAI-compatible request plane or its
capability, quota, and quality-first routing rules.

## Scope

M6 defines and implements administrative configuration and key lifecycle management,
encrypted persistent provider-key storage, audit logging, status and statistics
inspection, and a single-container deployment configured through environment
variables, mounted secrets, and one persistent volume. The design is recorded in
ADR-0014 and ADR-0015; implementation is split into later batches.

The Web UI is a later milestone. When introduced, it must use the Admin API and must
not access persistence or administrative logic directly.

## Requirements

### Admin API surface

The authenticated administrative surface provides CRUD for:

- providers and provider keys: create, list metadata, rotate, disable, and delete;
- models and their capability entries, including provenance and source metadata;
- quota estimates and cooldown policies;
- routing weights and fallback policies;
- service status, health, and aggregate request statistics.

Provider key values are write-only. Create and rotation requests accept a secret;
reads return a stable alias and metadata only. Responses, errors, audit records, and
logs never contain key material, ciphertext, or a fragment of either.

An administrative mutation is visible to the next request without a process restart.
It is validated and persisted atomically, then published as an immutable
configuration snapshot. Requests already in flight continue with the snapshot they
started with.

Capability mutations are subject to the existing capability validation: published
and measured capabilities require a source, assumed capabilities must not carry one,
and assumed values never satisfy an eligibility requirement.

### Authentication and network exposure

Every `/admin/v1/` route requires a bearer credential supplied through an
environment variable or mounted secret. The credential is compared in constant
time. Missing or invalid credentials return `401`; no administrative route is
anonymously accessible. The credential is separate from provider keys and master
encryption keys, and is never stored in the database.

The container listens on all interfaces internally and publishes only to the host's
loopback interface by default. An operator may explicitly publish a private
interface or private-network deployment; Admin API authentication remains mandatory
in every exposure mode. Public anonymous access is out of scope. Network placement is
defense in depth, not a substitute for authentication.

The unauthenticated `/health` liveness endpoint remains outside `/admin/v1/` so the
container healthcheck works without a credential. The Admin API's authenticated
status and health views are separate and expose operational detail.

### Provider-key encryption and rotation

Provider keys are encrypted by the application with AES-256-GCM before persistence.
The implementation uses the maintained `cryptography` package and a fresh 96-bit
random nonce per encryption; the authenticated data binds the envelope schema
version, alias, provider, and key-version id. No custom cryptography is permitted.

The encryption key ring is supplied at runtime from environment variables or a
mounted secret, never stored beside the ciphertext in the database, image, or source
repository. The ring has one active version for new writes and may retain older
versions for decryption. The master key ring is independent of the Admin API bearer
credential.

Ciphertext records include a non-secret key-version id and a versioned envelope. The
key manager resolves a selected alias to plaintext on demand for a dispatch;
plaintext exists only at the API boundary and in process memory for that call, is
never cached across requests, and is never written to logs, audit records, errors,
or traces.

A managed record is authoritative for its alias. Environment-supplied keys remain a
bootstrap and legacy source for aliases with no managed record. Environment keys are
never silently imported into the database; an import is an explicit operator action.
A managed record that is disabled or cannot be decrypted does not fall back to an
environment key of the same alias.

During rotation, the operator configures the new encryption key while retaining the
prior key. New or rotated keys use the active version; existing records remain
readable until re-encrypted. After re-encryption is verified, the old version can be
retired; removing a version that is still referenced, or starting without a
referenced version, fails closed and leaves the ciphertext intact. If a required
decryption key is absent or authentication fails, startup or key use fails closed
and does not overwrite stored ciphertext.

The security boundary is at-rest protection: database files, volume snapshots,
backups, and image layers. It does not protect against a compromised process or host
that can read the master key. No HSM or external KMS is introduced in M6; losing the
master key makes managed provider keys unrecoverable.

### Persistence decision

SQLite remains the selected persistence technology for M6, as recorded in
ADR-0014. It is the existing embedded ACID store, supports the single-node
deployment and current transaction needs, requires no sidecar service, and already
has WAL operation and versioned Alembic migrations.

All managed state is accessed through an explicit storage boundary: a
`StorageBackend` protocol with per-aggregate repository methods. Admin services
depend on that protocol; SQLite is the only concrete implementation registered in
M6. Existing quota and telemetry persistence is adapted behind the boundary where
the Admin API reads or writes it, without changing its schema, transaction semantics,
or retention behaviour.

No external persistence service is introduced in M6. The roadmap's "selected and
introduced based on demonstrated requirements" deliverable is satisfied by the
recorded evaluation: the demonstrated single-process, single-operator workload
selects SQLite and does not justify Redis, PostgreSQL, or another external service.
Reconsider the decision only on measured evidence: sustained write contention,
multi-process operation, or recovery requirements SQLite cannot meet. Redis is not a
committed requirement.

### Audit and privacy

Administrative mutations produce append-only audit records with UTC time,
authenticated actor (`operator`), action, resource type and stable resource ID,
outcome, and request correlation ID. The mutation and its audit record are committed
in one transaction; if the audit write fails, the mutation fails and is not applied.
No administrative write can be persisted without its audit record.

Audit records exclude provider-key values, encryption material, request prompts,
tool declarations and results, and completion contents. Failed authentication is
recorded as a security event without recording the supplied credential. Key
decryption failures are recorded by alias, provider, and key version only.

Audit records are immutable for their retention window: the repository exposes
append and list operations only, there is no update or delete API, and retention
pruning is the sole deletion path. The default retention is 90 days, configurable by
the operator; pruning removes only records older than the configured window and is
itself recorded as a content-free maintenance event. A retention failure never
blocks the request plane.

Request statistics are aggregate operational metadata only. They are read from the
existing telemetry and quota aggregates through the storage boundary and do not
expose prompt or completion content. The public request plane remains distinct from
the administrative surface.

### Configuration precedence and runtime application

Startup applies environment and `config.yaml` defaults first, runs migrations, then
loads managed records from SQLite. A managed record overrides the environment or
`config.yaml` value for the same resource. Resources with no managed record continue
to use their environment or `config.yaml` value.

An administrative mutation is validated against the same rules as startup
configuration, persisted in one transaction with a monotonic configuration revision,
and then published as an immutable snapshot. The next request uses the new snapshot;
requests already in flight keep the snapshot they started with. A stale revision
returns `409` and no change is applied. A failed validation, persistence, or publish
leaves both the persisted state and the active snapshot unchanged.

Environment keys are not imported into managed storage at startup. An explicit
import operation may be provided later; until then, an alias is either managed or
environment-supplied.

### Routing invariants

Administration changes configuration and observes state; it does not introduce a new
routing algorithm. M6 preserves capability filtering before scoring, quota and
cooldown eligibility, exact-model semantics, quality-first selection for
router-controlled requests, the strict no-paid-fallback invariant, and provider
adapter isolation. A managed configuration snapshot is subject to the same
validation and routing contract as environment or `config.yaml` configuration.

### Deployment

The supported deployment is one container with configuration supplied primarily by
environment variables and mounted secrets, plus one persistent data volume for
SQLite, encrypted provider-key records, and audit history. The container does not
require Redis, a hosted database, or another external service. The host published
port binds to loopback by default; the container itself listens on all interfaces so
the healthcheck and published port work.

Startup validates required credentials, the master key ring, and database migrations
before serving traffic. Migrations are applied before readiness; a migration failure
preserves the prior database and prevents readiness. The database volume and the
master key ring are both required for recovery; neither is sufficient alone. Losing
the encryption key makes encrypted provider keys unrecoverable.

## Behavioral Rules

1. No `/admin/v1/` operation is performed without a valid bearer credential;
   `/health` remains the only unauthenticated operational endpoint.
2. Provider-key plaintext exists only at the API boundary and in memory as needed for
   provider dispatch; persistent storage contains authenticated ciphertext.
3. Provider-key reads return an alias and metadata, never plaintext, ciphertext, or a
   masked fragment.
4. Rotation supports an overlap period with multiple decryption key versions.
5. Audit records are append-only for their retention window and contain no secret or
   request content.
6. A successful administrative mutation is visible to the next request without a
   restart, and a failed mutation leaves both persisted state and the active snapshot
   unchanged.
7. Configuration mutations are validated and persisted atomically and do not bypass
   the normal router configuration interfaces.
8. An unavailable or invalid encryption key prevents secret use; the service never
   silently replaces or overwrites unreadable records.
9. A managed key record is authoritative for its alias; there is no silent import
   from the environment and no silent fallback to an environment key.
10. Routing outcomes obey the existing routing contract regardless of whether
    configuration originated in the Admin API, environment defaults, or
    `config.yaml`.
11. No administrative mutation is committed without its audit record.
12. Administrative statistics contain operational aggregates only, never request
    content.

## Acceptance Scenarios

1. **Unauthenticated request.** A request to any `/admin/v1/` route without a bearer
   credential receives `401` and cannot read or mutate administrative state. `/health`
   still answers without a credential.
2. **Authenticated key creation.** An authorized operator creates a provider key; the
   response contains an alias, the database contains AES-256-GCM ciphertext, and
   neither the response nor any log contains the submitted value or a fragment of it.
3. **Key rotation.** The operator activates a new encryption-key version while
   retaining the prior version, re-encrypts records, verifies they remain usable, and
   then removes the old version.
4. **Missing decryption key.** Starting with a stored key whose version is not
   configured fails closed without deleting or replacing that record.
5. **Admin audit.** A configuration mutation, a rejected mutation, and a failed
   authentication produce content-free audit or security records with actor, action,
   resource, outcome, timestamp, and correlation ID.
6. **Persistence.** A restart with the same data volume and master key ring restores
   configuration, audit history, and provider-key usability.
7. **Routing preservation.** An administrative policy update changes only the
   configured values; all candidate filtering, exact-model, quality, quota, cooldown,
   and no-paid-fallback rules remain in force.
8. **Single-container operation.** A fresh container starts with environment
   configuration, mounted secrets, and an attached persistent volume without an
   external store.
9. **Statistics privacy.** Admin statistics expose operational aggregates and no
   prompt, response, or tool content.
10. **Runtime configuration.** An authenticated weight change is used by the next
    `free` request without a restart; a request already in flight completes under the
    snapshot it started with.
11. **Configuration precedence.** A managed record overrides the environment default
    for its resource; an environment key with no managed record remains usable; a
    disabled managed key is unusable and does not fall back to the environment.
12. **Audit retention.** No API can update or delete an audit record; retention
    pruning removes only records older than the configured window.

## Edge Cases

- Empty, malformed, or unsupported encryption-key configuration prevents startup.
- An unknown provider-key alias returns a normalized not-found response without
  revealing whether another secret exists.
- Concurrent administrative writes use a configuration revision and return `409` for
  a stale write instead of losing an update.
- Database migration failure prevents readiness and preserves the prior database.
- Admin authentication failure must not block the separately configured
  OpenAI-compatible request plane from returning its own normal response.
- A managed key that is disabled or cannot be decrypted is unusable; it does not fall
  back to an environment key of the same alias.
- An audit write failure rolls back the administrative mutation.
- A retention failure is logged and does not affect request serving.
- A capability mutation with missing source for a measured or published capability,
  or with a source on an assumed capability, is rejected.
- A process restart after a committed mutation re-reads managed state, even if the
  in-memory snapshot was lost.

## Error Behavior

Admin API errors use a stable JSON envelope with a machine-readable code, safe
message, and request ID. Authentication failures return `401`, authorization
failures return `403` if future policy adds them, missing resources return `404`,
validation conflicts and stale revisions return `409` or `422`, and unavailable
administrative state returns `503`. Error details never include secrets, ciphertext,
or request content.

## Security / Privacy Considerations

The Admin API credential and encryption key ring are separate secrets. Provider-key
ciphertext, encryption version, and aliases are metadata and ciphertext; plaintext
keys and master encryption keys remain outside persistence. Encryption-key backup is
an operator responsibility and must be documented alongside database backup. Audit
logging follows the same no-prompt-content rule as request logging.

At-rest encryption protects database files, volume snapshots, backups, and image
layers. It does not protect against a compromised process or host that can read the
master key. No HSM or external key-management service is introduced in M6.

## Explicit Non-Goals

- Public anonymous SaaS access, billing, subscriptions, multi-tenancy, RBAC, or
  enterprise SSO.
- Redis or any other external store without demonstrated requirements.
- An HSM, external KMS, or hosted secret manager.
- Routing algorithm or core routing-concept redesign.
- Web UI implementation in M6.
- Returning provider-key plaintext, ciphertext, or a masked fragment from any read
  endpoint.
- Persisting prompts, completions, tool declarations, or tool results.
- Cryptographic immutability beyond the retention window; append-only policy and
  retention pruning define the guarantee.

## Clarifications Recorded

- **Authentication:** Admin API bearer credential from a runtime secret, required
  for every `/admin/v1/` route. `/health` is a separate unauthenticated liveness
  probe. Network binding is defense in depth, not a substitute for authentication.
- **Encryption boundary:** application-layer AES-256-GCM before persistence, with a
  runtime key ring; the database volume can be backed up independently, and
  ciphertext is useless without the master key (ADR-0015).
- **Key reads:** alias and metadata only; no plaintext, ciphertext, or masked
  suffix. #28 has been aligned with this contract.
- **Rotation:** overlap old and new key versions; use a key-version id per envelope,
  re-encrypt, verify, then retire. Missing versions fail closed.
- **Key resolution:** decrypt on demand for a dispatch; plaintext is not cached
  across requests; managed records take precedence and never silently fall back to
  the environment.
- **Network exposure:** host publish is loopback by default; explicit private
  exposure is allowed only with authentication still enabled. The container listens
  on all interfaces internally.
- **Audit privacy:** same content exclusion as request logs; audit records are
  append-only for a default 90-day retention window, with pruning as the only delete
  path.
- **Persistence:** retain SQLite behind a `StorageBackend` boundary (ADR-0014).
  Evaluation does not justify an external service; Redis remains deferred. This
  satisfies the roadmap's "selected based on demonstrated requirements" wording
  without adding an unrelated service.
- **Runtime application:** managed configuration is validated, persisted with a
  revision, and published as an atomic snapshot; the next request uses it and
  in-flight requests keep their snapshot.
- **Precedence:** managed records override environment and `config.yaml` values;
  environment keys remain for unmanaged aliases; no silent import.
- **Statistics:** aggregate metadata from the existing telemetry and quota stores,
  read through the storage boundary; no request content.
- **Routing:** management interfaces do not change the established routing pipeline
  or its strict $0 invariant.
