# Task Breakdown: M6 Managed Router

**Feature ID:** `007-managed-router`
**Planning issue:** #40
**Companion documents:** `spec.md` (behavioral contract), `plan.md` (approach)
**Design ADRs:** ADR-0014 (SQLite and storage boundary), ADR-0015 (encrypted
provider-key storage and rotation)

Task numbers continue from M5's T110. M6 begins at T111. Implementation batches
correspond to the M6 child issues (#30, #28, #29) and close out under epic #27; open
each child issue as its batch starts.

## Ordering Rationale

```text
Batch 0  design, persistence decision and ADRs (this document, #40)
              │
              ▼
Batch 1  storage boundary + managed schema (#30)
              │
              ▼
Batch 2  encrypted key storage, resolution and rotation (#28)
              │
              ▼
Batch 3  admin authentication + read surface (#29)
              │
              ▼
Batch 4  configuration mutations, runtime snapshots and audit (#29)
              │
              ▼
Batch 5  container, recovery and milestone verification (#27 close-out)
```

Secrets must not be persisted before encryption and rotation exist, so the storage
boundary and schema land first. Every `/admin/v1/` route must be protected before the
API surface grows. Mutations follow the audit boundary so no administrative write can
ship without an audit record. Runtime configuration is published as an immutable
snapshot; no batch may mutate live router objects directly.

The start/target dates currently on #28 and #30 predate the decision that the storage
boundary lands first; re-sequence those issue dates when the batches start rather than
implementing #28 ahead of #30.

## Batch 0: Milestone Design (planning, no code)

**Maps to GitHub Issue:** `#40 Milestone Planning & Managed Router Design`

Boxes are checked when the design PR is merged, not when the drafts are written.

- [x] **T111: Author the M6 specification, implementation plan, task breakdown and
  ADRs.** Record the Admin API surface, mandatory authentication, AES-256-GCM key
  storage, versioned rotation, runtime configuration model, audit privacy and
  retention, persistence evaluation, deployment model, and routing invariants.
  ADR-0014 records SQLite plus the storage boundary; ADR-0015 records encrypted key
  storage and rotation.
- [x] **T112: Evaluate persistence against demonstrated requirements and define the
  storage boundary.** Compare SQLite, Redis and PostgreSQL across semantics,
  concurrency, operations, container fit, migrations, performance, backup/recovery
  and Admin API fit. Select SQLite, define `StorageBackend`, record that no external
  service is introduced, and reconcile the roadmap's "selected and introduced"
  wording with the evidence. Confirm Redis is not a committed requirement.
- [x] **T113: Resolve design questions before key persistence.** Specify AES-256-GCM
  with a runtime key ring, alias-only reads, on-demand decryption, managed-vs-
  environment precedence, no silent import or fallback, fail-closed rotation,
  configuration revisions and atomic snapshot publication, bounded audit retention,
  and `/health` separation from `/admin/v1/`.

**Verification & Stop:**

1. Confirm every issue #40 acceptance criterion maps to `spec.md`, `plan.md` and this
   task breakdown.
2. Confirm every open design question in #40 is answered with a recorded decision.
3. Confirm the persistence evaluation covers every roadmap criterion, defines the
   boundary, and does not treat Redis as a committed requirement.
4. Confirm routing concepts and the strict $0 invariant are unchanged.
5. **STOP for design review before Batch 1 persists any provider-key material.**

---

## Batch 1: Storage Boundary and Managed Schema

**Maps to GitHub Issue:** `#30 External Persistence Layer Abstraction`

- **T114:** Define the `StorageBackend` protocol with per-aggregate repository
  methods for managed configuration, provider-key envelopes, audit events, quota and
  telemetry read models. Make Admin services depend on the protocol, not on SQLite,
  `aiosqlite` or SQLAlchemy directly.
- **T115:** Add Alembic revisions for managed configuration, provider-key envelopes,
  audit events and the configuration revision. Adapt existing quota and telemetry
  persistence behind the boundary where the Admin API reads or writes it, without
  changing its schema, transaction semantics or retention behaviour.
- **T116:** Add protocol conformance, transaction-rollback, revision-conflict and
  migration tests. Confirm existing quota, telemetry and routing tests pass unchanged.

**Batch 1 stop condition:** the storage boundary is defined and tested, the SQLite
adapter is the only registered implementation, and no provider key is stored yet.

---

## Batch 2: Encrypted Key Storage and Rotation

**Maps to GitHub Issue:** `#28 Encrypted Persistent Secrets & Key Storage Engine`

- **T117:** Add runtime key-ring configuration and AES-256-GCM encryption through the
  maintained `cryptography` package. Read `ROUTER_KEY_RING_ACTIVE` plus
  `ROUTER_KEY_RING_<VERSION>` (base64 32-byte keys) or the mutually exclusive
  `ROUTER_KEY_RING_FILE` JSON form. Implement the versioned envelope, nonce
  generation, AAD binding (schema version, provider, alias, key-version id), and
  fail-closed parsing. Reject malformed or missing required key versions at startup;
  require the ring only once a managed envelope exists.
- **T118:** Add encrypted key create, read-metadata, disable and delete operations as
  internal secret-store service operations. Batch 2 exposes no `/admin/v1/` route and
  writes no audit event; Batch 4 wraps these operations and their audit event in one
  unit of work. Reads return provider, alias and metadata only; plaintext is accepted
  once at the Admin boundary, never logged or audited, and never stored. Resolve
  managed keys for dispatch on demand through the key manager, with no cross-request
  plaintext cache and no fallback to an environment key for a managed
  `(provider, alias)`; deleting a record restores any environment key for that pair.
  Every key lifecycle mutation checks and advances the deployment configuration
  revision.
- **T119:** Add key-version rotation: new writes use the active version, old records
  remain readable during overlap, re-encryption rewrites and verifies records, and a
  version is retired only when unreferenced. A rotation run is one transaction and
  advances the deployment revision once; a stale expected revision aborts it before
  any ciphertext changes. Removing a referenced version or starting without it fails
  closed without overwriting ciphertext.
- **T120:** Test ciphertext integrity, tampering of nonce/ciphertext/AAD, wrong
  key/version/provider/alias, missing-key behavior, rotation overlap and retirement, dispatch
  decryption, and plaintext exclusion from storage, responses, logs and audit.

**Batch 2 stop condition:** no provider-key plaintext or fragment appears in SQLite,
logs, audit or read responses; rotation is verified end to end.

---

## Batch 3: Admin Authentication and Read Surface

**Maps to GitHub Issue:** `#29 Administrative Management API Endpoints`

- **T121:** Add the `/admin/v1/` bearer-authentication dependency, constant-time
  credential comparison and stable error envelope. Ensure every administrative route
  is protected before exposing it. Keep `/health` unauthenticated and separate from
  authenticated status/health views.
- **T122:** Add authenticated reads for providers, models and capabilities, key
  aliases and metadata, quota estimates and cooldown policies, routing weights and
  fallback policies, status and health, and aggregate request statistics. Read
  statistics from the existing telemetry and quota aggregates through the storage
  boundary; never expose request content.
- **T123:** Test absent and invalid credentials, authorized reads, alias-only key
  responses, statistics privacy, and the `/health` versus admin-health distinction.

**Batch 3 stop condition:** every `/admin/v1/` route rejects unauthenticated access,
reads are secret-safe, and no mutation route exists yet.

---

## Batch 4: Configuration Mutations, Runtime Application and Audit

**Maps to GitHub Issue:** `#29 Administrative Management API Endpoints`

- **T124:** Add validated mutations for providers and keys, models and capability
  entries (including provenance/source rules), quota estimates, cooldown policies,
  routing weights and fallback policies.
- **T125:** Add transactional configuration updates with a monotonic revision and
  `409` on stale writes. Build the candidate configuration, validate it, persist it
  with its audit record, and publish it as a single immutable snapshot. The next
  request uses the new snapshot; in-flight requests keep theirs. Managed records
  override environment and `config.yaml` values; no silent import or fallback.
- **T126:** Add append-only audit records for successful mutations, rejected
  mutations, failed authentication and key-decryption failures. Commit the audit
  record in the mutation transaction so a failed audit rolls back the mutation.
  Exclude all secret and request content. Add bounded retention pruning as the sole
  delete path, defaulting to 90 days.
- **T127:** Test runtime application without restart, in-flight snapshot isolation,
  stale-revision conflicts (including provider-key lifecycle mutations), precedence
  and no-fallback behavior, capability
  provenance validation, audit append-only/retention behavior, decryption-failure
  audit, and routing invariants/restart persistence after each mutation class.

**Batch 4 stop condition:** mutations apply without a restart, no mutation commits
without its audit record, and routing behavior is unchanged.

---

## Batch 5: Managed Deployment and Recovery Verification

**Maps to epic close-out:** `#27 [M6 Epic] Managed Router`

- **T128:** Configure the single container for environment-driven settings, mounted
  runtime secrets, a persistent SQLite volume, loopback host publishing, a separate
  unauthenticated `/health` probe, and migrations applied before readiness.
- **T129:** Document and rehearse backup and restore for both the database and the
  key ring; verify rotation, migration failure handling and database recovery in a
  disposable volume. State that losing the master key makes managed keys
  unrecoverable.
- **T130:** Run `make check`, `make test-hermetic`, container build/smoke checks,
  authentication checks and the M6 acceptance scenarios. Record actual results before
  closing M6.

**Batch 5 stop condition:** the container starts without an external store, recovery
is rehearsed, every exit criterion has evidence, and the report states any carried
item.

## Exit Criteria

| Criterion | Source | Status | Evidence |
| :--- | :--- | :--- | :--- |
| Provider keys encrypted at rest with standard cryptography | ROADMAP M6, epic #27 | Planned | Scenarios 2–4; T117–T120; ADR-0015 |
| Admin API provides full CRUD for keys, providers, models, quotas and routing policies | ROADMAP M6, epic #27 | Planned | Scenarios 7, 10; T122, T124, T125 |
| Persistence layer is abstracted to support pluggable backends | Epic #27, issue #30 | Planned | T114–T116; ADR-0014 |
| Audit records are immutable for their retention window | Epic #27 | Planned | Scenarios 5, 12; T126–T127 |
| No administrative write without an audit record | Spec § Audit | Planned | T126; Scenario 5 |
| Runtime configuration applies without restart and without partial state | Spec § Runtime | Planned | Scenario 10; T125, T127 |
| Managed records override environment defaults with no silent import or fallback | Spec § Precedence | Planned | Scenario 11; T125, T127 |
| Routing invariants and strict $0 are unchanged | CONSTITUTION §2.1, §7.2; ROADMAP §3.16 | Planned | Scenario 7; T127, T130 |
| Single container with no external store | ROADMAP M6 | Planned | Scenario 8; T128–T129 |
| No secret or request content in reads, statistics, audit or logs | CONSTITUTION §9 | Planned | Scenarios 2, 9, 12; T120, T123, T126 |
| `make check` and `make test-hermetic` are green | CI gate | Planned | T130 |

## Carried Items

- **OpenAI-valid text-only content arrays:** carried from M4 through M5; still open.
- **Live organic `429` observation:** not observed in M5's six normal live requests;
  M6 telemetry should capture one if it occurs naturally, without fault injection.
- **Per-key reliability:** deferred; the estimator unit remains `(provider, model_id)`.
- **Semantic quality estimation / feedback signals:** deferred; structural validity
  only.
- **Estimator correction from `quota_error_ratio`:** deferred; recorded and reported,
  not acted on.
- **Multi-hop fallback chains:** deferred by the M6 non-goals.
- **M5 default tuning remains a sensitivity demonstration, not proof of optimality:**
  the 3600 s half-life and 0.5 floor are retained as shipped defaults.

## Acceptance Traceability

### Issue #40 acceptance criteria

| Criterion | Specification / task |
| :--- | :--- |
| Admin API and authentication agreed; anonymous access rejected | `spec.md` Admin API, Authentication; T113, T121 |
| Encryption and rotation agreed before key persistence | `spec.md` encryption and rotation; T113, T117–T119; ADR-0015; Batch 2 gate |
| Persistence chosen from requirements and evaluation recorded | `plan.md` Persistence Technology Evaluation; T112; ADR-0014 |
| Core routing concepts unchanged | `spec.md` Routing invariants; T125, T127 |
| Feature spec, plan and tasks present in the standard folder | `007-managed-router/`; T111 |

### Issue #40 tasks and batch mapping

| #40 task | Specification / task |
| :--- | :--- |
| Define the Admin API surface | `spec.md` Admin API; T122, T124 |
| Define authentication; reject unauthenticated access | `spec.md` Authentication; T121 |
| Define encryption and rotation before persisting keys | `spec.md` encryption/rotation; T117–T119 |
| Evaluate persistence technologies | `plan.md` evaluation; T112 |
| Confirm Redis is not committed | T112; ADR-0014 |
| Define single-container deployment | `spec.md` Deployment; T128 |
| Define audit logging and preserve routing concepts | `spec.md` Audit, Routing; T126, T127 |
| Confirm the Web UI consumes the Admin API | `spec.md` Scope; `plan.md` Interfaces (M7 constraint) |

| Batch | Issue | Scope |
| :--- | :--- | :--- |
| 0 | #40 | Design, evaluation, spec/plan/tasks and ADRs |
| 1 | #30 | Storage boundary, schema and protocol tests |
| 2 | #28 | Encrypted keys, resolution and rotation |
| 3 | #29 | Authentication and read surface |
| 4 | #29 | Mutations, runtime snapshots and audit |
| 5 | #27 | Container, recovery and milestone verification |
