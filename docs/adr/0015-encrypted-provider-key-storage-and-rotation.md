# ADR-0015: Provider Keys Are Stored as Versioned AEAD Ciphertext and Rotated by Key Version

**Date:** 2026-12-11
**Status:** Accepted
**Driver:** Robert Gibb (Wan Toc)
**Amends:** ADR-0002 (provider-key material may now be persisted, but only as
ciphertext; the master key still comes from the environment)
**Constrained by:** ADR-0003 (key pool selection), CONSTITUTION §2.1 (hard $0),
§8.2 (administrative access), §9 (privacy and explainability)
**Related:** `specs/007-managed-router/spec.md` § Provider-key encryption and
rotation; `specs/007-managed-router/plan.md` § Data / Persistence Changes

## 1. Context

ROADMAP Milestone 6 requires encrypted persistent storage for provider API keys,
key lifecycle management, and an Admin API that can create, rotate, disable and
delete keys without editing files. Issue #28 asks for authenticated encryption,
secure nonce and salt handling, a re-encryption utility, and no plaintext key in
logs, exception traces or read responses. Issue #40 requires the encryption and
rotation approach to be decided before any key material is persisted.

Today provider keys are supplied by the environment and selected from a pool
(ADR-0002, ADR-0003); nothing is persisted. M6 changes that: the Admin API accepts
a key, the router must use it for outbound requests, and the database must hold
only something useless to anyone who copies the database volume or a backup.

Four facts bound the decision:

- **The database is the likely leak point.** It is backed up, mounted, copied for
  debugging, and may end up in an image layer by mistake.
- **The request plane needs plaintext.** A hash or a one-way token cannot
  authenticate to a provider.
- **Rotation must not require re-entering every key.** A single master key with no
  version would force an all-or-nothing re-encryption or a plaintext export.
- **The operator is one person.** There is no HSM, KMS or multi-tenant key
  authority, and adding an external secret service is outside M6's demonstrated
  requirements.

## 2. Decision

**Provider keys are encrypted by the application with AES-256-GCM before
persistence, stored as a versioned envelope, and rotated through a key ring that
retains prior versions for an overlap period. Reads never return plaintext,
ciphertext, or a masked fragment.**

1. **Construction.** AES-256-GCM, with a fresh 96-bit random nonce per encryption,
   a 128-bit tag, and additional authenticated data binding the envelope version,
   provider, alias and key-version id. The implementation uses the maintained
   `cryptography` package, which is added to runtime dependencies in Batch 2 before
   the first key is persisted. Custom cryptography is prohibited. If the Batch 2
   dependency check rejects `cryptography`, the only permitted substitute is
   ChaCha20-Poly1305 via another maintained library, recorded as an amendment to
   this ADR; the envelope and rotation design do not change.
2. **Envelope.** The stored record is self-describing and versioned: schema version,
   provider, alias, key-version id, nonce, ciphertext (with tag), and timestamps. A
   key is identified by the pair `(provider, alias)`: the alias is stable and unique
   within its provider, and is the operator-facing identifier inside that provider.
   The same alias under two providers is two distinct credentials. Ciphertext is
   bound to its provider, alias and key version, so a record cannot be transplanted
   onto another credential or provider.
3. **Key ring.** Master keys are supplied at runtime from environment variables or a
   mounted secret, never from the database, image or repository. The ring has one
   active version for new writes and any retained older versions for decryption. The
   Admin API bearer credential is a separate secret and cannot decrypt provider
   keys. Version ids are lowercase letters, digits and underscores. The environment
   form is `ROUTER_KEY_RING_ACTIVE` plus `ROUTER_KEY_RING_<VERSION>` holding standard
   base64 for exactly 32 bytes; the mounted form is a
   `ROUTER_KEY_RING_FILE` JSON secret with `active` and `keys` entries. The two forms
   are mutually exclusive. Malformed configuration, a missing active version or a
   persisted envelope referencing an unconfigured version fails startup closed
   without changing ciphertext. The ring is required once a managed envelope exists.
4. **Read behaviour.** Admin reads return the provider, alias and metadata only. There is no
   plaintext, no ciphertext, and no masked suffix such as `sk-...abcd`. The alias is
   sufficient for an operator to identify a credential; any fragment of the secret
   reduces its entropy for no operational gain. #28 has been aligned with this
   contract.
5. **Write path.** The Admin API accepts a provider key once over the authenticated
   administrative channel, validates the surrounding metadata, encrypts it, persists
   the envelope, and returns the provider and alias. The plaintext is not written to disk, logs,
   audit records, error bodies or traces, and is not retained after the request.
6. **Dispatch path.** The existing key manager resolves a selected `(provider, alias)`
   to its managed record; the secret store decrypts the envelope on demand for that
   dispatch. Plaintext exists only in process memory for the duration of the call and
   is not cached across requests. If decryption fails, that credential is unusable;
   the request follows the existing error and fallback rules rather than using a
   different secret.
7. **Source precedence.** A managed record is authoritative for its `(provider, alias)`.
   Environment-supplied keys remain a bootstrap and legacy source for pairs with no
   managed record. Environment keys are never silently imported into the database;
   an import is an explicit operator action. A managed record that is disabled or
   cannot be decrypted does not silently fall back to an environment key of the same
   pair. Deleting a managed record removes the override, so an existing environment
   key for that pair becomes usable again; disabling the record is the way to keep
   it suppressed.
8. **Rotation.** New writes use the active key version. Reads use the record's
   version. A rotation run is one transaction and advances the deployment revision
   once; it checks the expected revision before rewriting anything, and a stale
   revision aborts the run. Re-encryption rewrites records from an older version to
   the active one, verifies that each rewritten record decrypts, and only then may the
   old version be retired. Removing a version that is still referenced, or starting
   without a referenced version, fails closed and leaves the ciphertext intact.
9. **Audit.** Key creation, rotation, disable, delete, failed authentication and
   decryption failures produce content-free audit or security records naming the
   provider, alias, key version, action and outcome. Audit metadata is a closed set
   of typed fields, not free-form JSON. They never contain key material, a fragment
   of it, or the master key. Batch 2 implements the secret store as an internal
   service with no administrative route; the administrative mutation layer added in
   Batch 4 is what commits each externally reachable mutation with its audit event.
10. **Security boundary.** This protects at-rest copies: the database, volume
    snapshots, backups and image layers. It does not protect against a compromised
    process or host that can read the master key. No HSM or external KMS is
    introduced in M6; losing the master key makes the managed provider keys
    unrecoverable.

## 3. Reasoning

**AEAD is the minimum that detects tampering.** Encryption without authentication
would let a damaged or edited row become a provider credential. GCM authenticates
the ciphertext and the associated data in one operation, and a failed tag is a
fail-closed condition rather than a corrupt key.

**Versioning is what makes rotation possible without a plaintext export.** A single
unversioned master key forces a stop-the-world re-encryption or a plaintext dump.
A key-version id in each envelope lets old and new records coexist during rollover,
and lets the service refuse to start rather than guess when a version is missing.

**AAD stops ciphertext transplantation.** Without authenticated metadata, a valid
ciphertext for one alias could be copied onto another row. Binding alias, provider,
key version and envelope schema to the tag makes that substitution fail.

**Alias-only reads remove a leak surface.** A masked suffix is still key material,
it invites screenshots and logs of real fragments, and it does not help an operator
who already has a stable alias. Returning only the alias is simpler and safer.

**On-demand decryption keeps plaintext short-lived.** Decrypting per dispatch costs
microseconds and avoids a long-lived plaintext cache that a crash dump or memory
scrape could expose. The key manager already owns selection; the secret store owns
decryption, so the two concerns stay separate.

**Separate secrets limit blast radius.** The Admin API token authenticates a human
or automation; the master key protects data at rest. Compromising one should not
imply the other, and neither belongs in the database.

**Fail-closed is the only honest failure mode.** A missing key, wrong version,
failed tag or malformed envelope must stop the affected credential. Silently
replacing, overwriting or falling back to another secret would hide corruption and
could send traffic with the wrong identity.

## 4. Alternatives Considered

**Plaintext or reversible obfuscation (base64, XOR).** Rejected outright: a database
copy or backup would contain usable credentials.

**Fernet.** Rejected: it is a sound standard construction, but it does not expose
associated data or a key-version concept, which this design uses for transplant
protection and rotation. AES-GCM with an explicit envelope is a better fit.

**OS keyring or platform keychain.** Rejected: the deployment is a headless
container with a mounted secret or environment variable. A keyring is not portable
across the supported hosts and would make backup and restore less predictable.

**External KMS or secret manager.** Out of scope for M6: it adds an external
dependency and a network failure mode without a demonstrated requirement. It remains
a future option behind the same secret-store boundary.

**Envelope encryption with a per-key data key (KEK/DEK).** Rejected for M6: the key
ring already provides versioned rotation, and a second layer adds wrapping,
unwrapping and recovery complexity that the single-operator deployment does not
need.

**One-way hash or fingerprint only.** Rejected: the request plane must present the
real key to the provider, so a hash cannot authenticate.

**Masked suffix in read responses.** Rejected: any fragment is still key material,
and the alias already provides a stable operator-facing identifier.

**Automatically importing environment keys at startup.** Rejected: it silently
materialises plaintext into the database, duplicates sources of truth, and makes
rotation and rollback harder. Import is an explicit operator action.

**Storing the master key beside the ciphertext.** Rejected: it defeats the purpose
of at-rest encryption; a database or volume copy would then contain both halves.

## 5. Consequences

### Positive

- **At-rest compromise is bounded.** A copied database, volume or backup yields
  ciphertext, not usable provider credentials.
- **Tampering is detected.** A modified envelope or transplanted ciphertext fails
  authentication instead of becoming a credential.
- **Rotation is possible without re-entering keys or exporting plaintext.**
- **Reads and audit records cannot leak key material** by construction.
- **The Admin API can manage keys without weakening the request plane's existing
  selection rules.**
- **No new external service is introduced.**

### Negative / Trade-offs

- **Losing the master key is unrecoverable.** Backup and restore must include the key
  ring, and the operator must understand that the database alone is insufficient.
- **Rotation is an operational procedure.** It requires overlap, verification and a
  deliberate retirement step; it is not automatic.
- **Per-dispatch decryption has a small cost** and the master key must be available
  to the process.
- **The threat model stops at the process boundary.** A compromised host or process
  with the master key can decrypt the stored keys.
- **Two key sources coexist during transition.** Managed records and environment
  slots need explicit precedence and an explicit import path, not an implicit one.
- **A dependency is added.** `cryptography` must be pinned, audited and included in
  the container image before the first key is persisted.
- **#28's earlier masking example is superseded.** The issue now matches the
  alias-only contract, so the implementation does not follow two different read
  contracts.

## 6. Verification

Discharged when:

1. A sentinel plaintext key never appears in the database, logs, audit records,
   error bodies or Admin read responses; reads return provider, alias and metadata
   only.
2. Tampering with the ciphertext, nonce or associated data, or using the wrong key,
   version or alias, fails closed without modifying the stored record.
3. Rotation with an overlap period decrypts old records, writes new records under the
   active version, re-encrypts and verifies them, and retires the old version only
   when it is unreferenced.
4. Starting without a referenced key version, or with a malformed master key, fails
   closed and preserves the ciphertext.
5. A restart with the same master keys restores provider-key usability; a missing
   master key does not fall back silently.
6. Dispatch decrypts a managed key on demand and routes normally; a disabled or
   undecryptable managed key does not fall back to an environment key for the same
   `(provider, alias)`, while deleting the managed record restores it.
7. `make check` and the container build/smoke workflow are green, including a
   dependency and licence check for the encryption library.
