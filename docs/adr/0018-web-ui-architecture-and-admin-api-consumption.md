# ADR-0018: Content-Free Web UI Shell Consuming the Admin API at `/admin`

**Date:** 2026-12-22
**Status:** Accepted
**Driver:** Robert Gibb
**Related:** `specs/009-extensible-provider-platform/spec.md` § 1 Admin API as
sole management boundary, § 2 Web UI shell and browser authentication,
§ 3 Web UI screens; `specs/009-extensible-provider-platform/plan.md`
§ Technical Approach, § UI Screen → Admin API Endpoint Mapping,
§ Packaging and Static Assets; ADR-0014 (SQLite and storage boundary);
ADR-0015 (encrypted provider-key storage)

## 1. Context

ROADMAP Milestone 7 and issue #32 introduce a Web Management Dashboard UI covering
overview gauges, key management, provider/model registry editing, quota and
cooldown visibility, a routing policy editor with simulated ranking preview, an
explainable routing decision explorer, and focused analytics. ROADMAP §9 requires
the Web UI to consume the Admin API rather than bypassing it, keeping all
administrative logic available to both humans and automation.

`CONSTITUTION.md` §3.1 fixes the core stack to Python 3.13, FastAPI, Pydantic,
HTTPX, and SQLite, and §3.2 requires single-node Docker deployment without
external services. The existing `Dockerfile` has only a Python build stage and a
minimal `python:3.13-slim` runtime stage. `src/free_router/api/admin_routes.py`
authenticates every `/admin/v1/*` route using `Authorization: Bearer <token>` and
provides no cookie login endpoint or CORS configuration.

M7 must choose:

1. the frontend architecture and packaging approach;
2. the mount path inside the single FastAPI application; and
3. how the browser authenticates against `/admin/v1/*` without weakening M6's
   security boundary.

## 2. Decision

**M7 implements the Web UI as a content-free Jinja2-rendered HTML shell and
static screen skeletons with vendored HTMX and minimal vanilla JS/CSS, mounted at
`/admin` in the existing FastAPI process. All operational reads and mutations are
consumed directly from `/admin/v1/*` JSON endpoints by browser-side JavaScript,
authenticating exclusively via operator-supplied bearer tokens held in browser
`sessionStorage`.**

1. **Stack and zero Node build stage.** HTML templates are rendered with Jinja2
   by FastAPI routes under `/admin`. They contain only static chrome and screen
   skeletons. Interactivity (screen navigation, modals, weight sliders, filter
   forms, lightweight SVG/canvas charts) uses small, dependency-free vanilla
   JS/CSS assets plus vendored HTMX shipped directly in the Python package. No
   Node.js runtime, npm lockfile, or frontend bundler stage is added to
   `Dockerfile`. HTMX may attach the bearer header via `htmx:configRequest` for
   shell interactions, but all operational calls target `/admin/v1/*` JSON.
2. **Mount path `/admin`.** The UI shell and static screen skeletons live under
   `/admin` (with `/admin/` serving the dashboard shell). `/` is left clear so
   clients never confuse the management UI with the OpenAI-compatible surface
   (`/v1/*`) or the unauthenticated container liveness probe (`/health`).
3. **Strict Admin API delegation and no server-rendered data fragments.** HTML
   routes under `/admin` never access SQLite, `StorageBackend`, `SecretStore`,
   `KeyManager`, `QuotaTracker`, or routing internals, and never call
   `AdminService` directly. They also never embed operational data in HTML, even
   after a bearer token is supplied. `/admin/v1/*` returns JSON exclusively;
   `/admin/*` returns only the content-free shell or static skeleton markup and
   assets. Every read, mutation, ranking preview, decision search, analytics
   query, and health check flows through the `/admin/v1/*` contract from browser
   JavaScript with the bearer header — never parallel logic and never a
   second server-side data path. Unauthenticated HTML reveals no provider names,
   models, key metadata, quotas, decisions, or statistics.
4. **Browser authentication reuses `Authorization: Bearer`.** When the user opens
   `/admin`, the content-free shell displays a minimal token-entry gate and
   sends all `/admin/v1/*` requests with `Authorization: Bearer <token>` once a
   token is entered. The browser stores the token in `sessionStorage` only (never
   `localStorage`, cookies, URL query strings, or server-side session tables) and
   attaches it to every `/admin/v1/*` request. Any `/admin/v1/*` `401` clears the
   token, discards displayed operational data, and returns to the gate. No cookie
   login endpoint, session table, or new authentication mechanism is introduced
   in M7.
5. **Single-container packaging.** Shell/skeleton templates, static screen
   assets, and vendored static libraries are bundled inside
   `src/free_router/ui/` and included in the wheel built by hatchling, so the
   existing two-stage Python `Dockerfile` continues to produce a self-contained
   non-root image with no network fetches at runtime (no CDN dependencies).
6. **Hard boundary for missing UI data.** Where an M7 screen requires data not
   yet exposed by M6's Admin API (routing decision history with rejection reasons
   and `request_id`, server-side simulated ranking preview, time-windowed
   analytics rollups, provider template catalog/registration snapshots, provider
   health checks, and health-gated enablement), M7 extends `/admin/v1/*` first so
   automation and the UI share one contract.

## 3. Reasoning

**Preserves single-container operational simplicity.** Adding Node.js and a
JavaScript toolchain solely to build a single-operator admin dashboard increases
image build complexity, dependency-audit surface (CVEs across npm packages), and
CI maintenance without adding capability the router needs.

**Respects the single-user security model without adding auth plumbing.** M6
already built constant-time bearer verification and audited `401` rejections on
every `/admin/v1/*` route. Reusing that header from `sessionStorage` keeps
authentication uniform across curl, scripts, and browsers, avoids CSRF risks
associated with ambient cookies, and avoids introducing server-side session state.

**Eliminates CDN and air-gap failures.** Vendoring HTMX (with pinned version
and integrity hash recorded in the repo) guarantees the dashboard renders cleanly
in local/private deployments without reaching external CDNs, matching
`CONSTITUTION.md` §2.2.

**No parallel UI logic.** Interactive weight sliders in the Routing Policy Editor
call a server-side `POST /admin/v1/routing/preview` endpoint that runs the real
`core/routing.py` scorer. The browser never reimplements weights, reliability
multipliers, tie-breaking, or hard capability filters in JavaScript. Keeping
HTML routes free of SQLite/AdminService data access also means the browser
cannot accidentally diverge into a second server-rendered mutation path.

**Keeps `/v1/*` and `/health` unambiguous.** Mounting at `/admin` keeps
OpenAI-compatible API clients and Docker's unauthenticated `/health` check
completely isolated from HTML routes.

## 4. Alternatives Considered

**React/Preact + Vite SPA in a multi-stage Node Dockerfile.** Rejected for M7:
richer ecosystem for complex multi-user SPAs, but disproportionate build, tooling,
and CVE-maintenance overhead for a single-operator dashboard whose screens are
primarily tables, forms, gauges, and sliders.

**Pure vanilla ES-module SPA (no HTMX, no templates).** Rejected: requires more
client-side DOM/state boilerplate for forms, validation error rendering, and
tables than content-free Jinja2 shells + HTMX while giving no meaningful
advantage.

**Server-rendered operational data pages or HTMX HTML data fragments.** Rejected:
would require either HTML routes to authenticate and read SQLite/`AdminService`
(creating a second server-side data path and duplicating `/admin/v1/*` query
semantics) or public data-fragment routes (which would expose operational data
without bearer auth). Treating HTML as a content-free shell and `/admin/v1/*` as
the only data source keeps one contract and one auth boundary.

**HttpOnly session-cookie login/logout endpoint.** Rejected for M7: adds CSRF
protection requirements, a new cookie-issuance endpoint, and a second auth path
alongside bearer tokens. Can be revisited if multi-user/RBAC arrives later.

**Mounting the UI at `/`.** Rejected: blurs the boundary between the
OpenAI-compatible proxy base URL and the operator console, and risks surprising
API clients or health probes hitting `/`.

**Client-side scoring preview in JavaScript.** Rejected: violates `ROADMAP.md`
§9 ("no parallel administrative logic in the UI") and would drift from M4/M5
scoring rules (and any future M8 advisory logic).

## 5. Consequences

### Positive

- **Zero Node/npm toolchain** in local development, CI, or `Dockerfile`.
- **One auth model** (`Authorization: Bearer`) across CLI automation and browser.
- **No CDN or external runtime dependency**; works fully offline/locally.
- **UI and automation share identical `/admin/v1/*` contracts**, including
  optimistic concurrency (`If-Match` / `expected_revision`), `409` conflict
  handling, and append-only audit events.
- **Content-free UI shell**: unauthenticated `GET /admin` exposes no operational
  data or metadata.

### Negative / Trade-offs

- **Operator must paste the bearer token per browser tab** (because
  `sessionStorage` does not persist across new tabs or restarts). Acceptable for
  a single trusted operator; never persist the token to `localStorage` by default.
- **Token travels in request headers from JS** rather than an HttpOnly cookie.
  Acceptable under strict Content-Security-Policy (no inline script injection,
  no third-party scripts, loopback-by-default exposure per M6).
- **Richer interactive visualizations** (e.g., complex zoomable charts) take
  slightly more manual SVG/CSS work than a JS charting framework.
- **Static HTMX asset must be pinned and updated deliberately** when security
  fixes are released.

## 6. Verification

Discharged when:

1. `/admin` loads from the router container with no Node stage in `Dockerfile` and
   no external CDN requests.
2. Unauthenticated `GET /admin` and every `/admin/*` HTML/skeleton route return
   only content-free markup with no provider, model, key, quota, or statistics
   data; HTML routes never call `AdminService`/`StorageBackend` or read SQLite,
   and `/admin/v1/*` returns JSON exclusively (no HTML fragments).
3. Authenticated UI operations call `/admin/v1/*` with `Authorization: Bearer`
   stored only in `sessionStorage`; a `401` clears the token and displayed data;
   client-side DOM rendering never injects server strings via `innerHTML`.
4. Policy preview calls `POST /admin/v1/routing/preview` and performs no scoring
   math in client-side JavaScript.
5. `make check` and `make docker` pass, including strict Content-Security-Policy
   and no-secret-leak checks on HTML/JS responses.
