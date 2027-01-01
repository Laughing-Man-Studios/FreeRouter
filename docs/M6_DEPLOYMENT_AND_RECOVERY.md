# M6 deployment, backup and recovery

This document is the operator procedure for the M6 Managed Router. It covers the
single-container deployment, the two independent runtime secrets, and the backup,
restore and key-version rotation steps required for recovery.

The normative behavior is in `specs/007-managed-router/spec.md`; ADR-0014 and
ADR-0015 record the persistence and encryption decisions.

## Deployment shape

The supported deployment is one container with:

- configuration supplied primarily by environment variables;
- an Admin API bearer credential supplied as an environment variable or a mounted
  secret file;
- a master key ring, independent of the Admin API credential, supplied as mounted
  JSON or `ROUTER_KEY_RING_<VERSION>` environment variables;
- one persistent volume mounted at `/data` for SQLite, encrypted provider-key
  records, audit history and quota/telemetry state;
- the host port published to loopback by default;
- an unauthenticated `/health` probe separate from authenticated `/admin/v1/health`.

No Redis, hosted database, HSM or other external service is required. Startup runs
Alembic migrations before the listener serves traffic. A migration failure prevents
readiness and leaves the existing database file in place.

## Secrets

The Admin API credential and the key ring are separate secrets. Never store either
inside the image, the SQLite database, the repository, or the same backup location as
the database if the backup might be exposed.

### Admin API token

Choose exactly one form:

- `ROUTER_ADMIN_TOKEN`: the token itself;
- `ROUTER_ADMIN_TOKEN_FILE`: a path to a file containing the token.

The token must be non-empty and must not contain a newline, carriage return or NUL.
When neither variable is set the router starts normally, `/health` and the request
plane work, and every `/admin/v1/*` route returns `503 admin_unconfigured`.

For Compose, put the token in `secrets/admin-token` without a trailing newline:

```bash
mkdir -p secrets backups
umask 077
printf '%s' 'replace-with-a-long-random-token' > secrets/admin-token
```

Then set `ROUTER_ADMIN_TOKEN_FILE=/run/secrets/admin-token` in `.env`. The
`./secrets` directory is mounted read-only at `/run/secrets`.

### Provider-key master key ring

The key ring has one active version for new writes and may retain older versions for
decryption. It is required before any managed provider key can be created. A missing
or malformed key, an unknown active version, or a stored envelope that references an
unconfigured version fails startup closed without changing ciphertext.

The recommended Compose form is a mounted JSON file at
`secrets/key-ring.json`:

```json
{"active": "v1", "keys": {"v1": "<standard-base64-of-exactly-32-bytes>"}}
```

Set `ROUTER_KEY_RING_FILE=/run/secrets/key-ring.json` in `.env`. Do not combine the
file form with `ROUTER_KEY_RING_ACTIVE` / `ROUTER_KEY_RING_<VERSION>`.

For a native process or an environment-driven container, set:

```bash
ROUTER_KEY_RING_ACTIVE=v1
ROUTER_KEY_RING_V1=<standard-base64-of-exactly-32-bytes>
```

Generate a version with Python:

```bash
python3 -c 'import base64, os; print(base64.b64encode(os.urandom(32)).decode())'
```

**Losing every copy of the key ring makes all managed provider keys unrecoverable.**
The database backup is useless for managed keys without the matching key-ring
backup. Keep the key ring in a separate secure location from the database backup and
do not rotate a version out while `GET /admin/v1/key-ring` still reports records using
it.

## First start

Create `.env` from `.env.example` and set at least:

```bash
GOOGLE_KEY_PRIMARY=<provider credential used when no managed key exists>
ROUTER_ADMIN_TOKEN_FILE=/run/secrets/admin-token
ROUTER_KEY_RING_FILE=/run/secrets/key-ring.json
ROUTER_AUDIT_RETENTION_DAYS=90
```

Start the service:

```bash
docker compose up -d --build
docker compose ps
```

Verify the unauthenticated liveness endpoint and the authenticated admin endpoint:

```bash
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/admin/v1/health \
  -H "Authorization: Bearer $(cat secrets/admin-token)"
```

A request to any `/admin/v1/*` route without a valid bearer credential must return
`401`. `/health` must still answer.

A fresh deployment may start with no key ring only while no managed key envelope
exists. Configure the key ring before creating the first managed key.

## Backup

The database and the key ring must be backed up together, but stored separately.
A database copy without the key ring cannot decrypt managed provider keys.

Stop the container for a consistent file-level snapshot, then archive the named
volume:

```bash
docker compose stop router
mkdir -p backups
docker run --rm \
  --volume free-router-data:/data:ro \
  --volume "$PWD/backups:/backup" \
  python:3.13-slim \
  tar -czf "/backup/router-data-$(date -u +%Y%m%dT%H%M%SZ).tgz" -C /data .
```

Back up the key ring separately:

```bash
cp -a secrets/key-ring.json /secure/location/key-ring-$(date -u +%Y%m%dT%H%M%SZ).json
```

Also back up the Admin API token and the environment configuration needed to start the
same deployment. The provider environment keys are not in SQLite unless they were
explicitly created as managed keys.

Verify the archive before relying on it:

```bash
tar -tzf backups/router-data-*.tgz | head
```

## Restore

Restore into the same named volume and supply the matching key ring. Never restore a
database against a different key ring and then overwrite or delete its encrypted
records; startup must fail closed instead.

```bash
docker compose down
docker run --rm \
  --volume free-router-data:/data \
  --volume "$PWD/backups:/backup:ro" \
  python:3.13-slim \
  sh -c 'find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} +;
         tar -xzf /backup/router-data-<timestamp>.tgz -C /data;
         chown -R 10001:10001 /data'
cp -a /secure/location/key-ring-<timestamp>.json secrets/key-ring.json
docker compose up -d
```

After startup, verify:

```bash
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/admin/v1/providers/google/keys \
  -H "Authorization: Bearer $(cat secrets/admin-token)"
curl -fsS http://127.0.0.1:8000/admin/v1/providers/google \
  -H "Authorization: Bearer $(cat secrets/admin-token)"
```

Managed key records must be listed as metadata only. A request that uses a managed key
must decrypt successfully; a missing or wrong master key returns `503` and records a
content-free decryption-failure audit event rather than falling back to the
environment key.

## Key-version rotation

Rotation keeps the old version available while records are re-encrypted:

1. Add a new key to the ring and make it active, retaining the old version:

   ```json
   {"active": "v2", "keys": {"v1": "<old>", "v2": "<new>"}}
   ```

2. Restart the container so the new ring is loaded.

3. Read the current deployment revision:

   ```bash
   curl -fsS http://127.0.0.1:8000/admin/v1/providers \
     -H "Authorization: Bearer $(cat secrets/admin-token)"
   ```

4. Rotate with that revision:

   ```bash
   curl -fsS -X POST http://127.0.0.1:8000/admin/v1/key-ring/rotate \
     -H "Authorization: Bearer $(cat secrets/admin-token)" \
     -H "If-Match: <revision>" \
     -H "Content-Type: application/json" \
     -d '{}'
   ```

5. Confirm `rotated_count` and `GET /admin/v1/key-ring` show no records on the old
   version before removing it from the ring. Retiring a version that is still
   referenced makes startup fail closed.

A stale `If-Match` aborts before any ciphertext is rewritten and returns `409`.

## Migration failure and recovery

Migrations run before the application becomes ready. If an upgrade fails:

- do not delete or replace the database file;
- the container must not become healthy;
- restore the last verified database archive into the data volume;
- restore the matching key ring and Admin API token;
- start again and verify `/health`, admin reads and managed-key decryption.

Rehearse this on a disposable volume, never on the only copy of production state.

## Security notes

- Never place tokens, key-ring material, plaintext provider keys, ciphertext or
  masked fragments in issue comments, logs, audit rows or commit history.
- The Admin API token and the key ring must not be the same secret.
- At-rest encryption protects database files, volume snapshots, backups and image
  layers. It does not protect against a compromised process or host that can read the
  master key.
- Backups contain metadata, ciphertext and audit history; treat them as sensitive even
  though provider keys remain encrypted.
- For the optional M8 advisory routing stage (off by default) and its third-party
  excerpt exposure, free-tier data-use caveat, caching, and per-client disable
  controls, see `docs/M8_ADVISORY_ROUTING_AND_PRIVACY.md`.
