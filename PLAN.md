# Asset Manager — Build Plan

> **Audience:** This document is the single source of truth for building this tool. It is written
> so that any coding agent (or human) can pick it up cold and execute it phase by phase.
> Read the whole document before writing code. `requirements.txt` in this directory lists the
> approved dependencies — do not add dependencies outside it without flagging the addition.

## 1. What we are building

A **low-footprint, self-hosted IT asset management tool** for internal company use:

- Track IT assets (laptops, monitors, phones, peripherals, licenses, network gear) through
  their lifecycle: procured → in stock → assigned → returned → repaired → retired/disposed.
- Assign assets to people, record history, attach evidence (photos, invoices, PDFs).
- Pull device/user inventory from external directory & MDM services (JumpCloud, Microsoft
  Intune first; connector design must allow adding more, e.g. Kandji, Jamf).
- Expose a clean, fully functional REST API (everything the UI can do, the API can do).
- Ship as a single Docker image, published automatically on version releases to `main`.

**Non-goals (keep footprint low):** no multi-tenancy, no message queues, no Redis, no
microservices, no SSO federation in v1 (design auth so OIDC can be added later), no
elaborate RBAC (two roles: `admin`, `viewer`).

## 2. Technology decisions (settled — do not re-litigate)

| Concern | Choice | Rationale |
|---|---|---|
| Language / framework | Python 3.12 + FastAPI | Async, automatic OpenAPI docs, small image, agent-friendly |
| Database | **SQLite by default**, Postgres optional via `DATABASE_URL` | Low footprint wins: one container, one volume, trivial backup. SQLAlchemy 2.x + Alembic keep the schema portable; Postgres is a config change, not a rewrite |
| ORM / migrations | SQLAlchemy 2.x (sync engine) + Alembic | Portable across SQLite/Postgres; sync is simpler and plenty fast at this scale |
| UI | Server-rendered Jinja2 + HTMX + Alpine.js + Tailwind CSS (compiled at build time, no CDN at runtime) | No SPA build complexity, no Node in the runtime image, instant pages, easy to keep flat/clean |
| File storage | Local filesystem under `/data/files` (same volume as SQLite DB), metadata in DB | Simplest thing that works; S3-compatible backend is a v2 concern |
| Background jobs | APScheduler inside the app process | Scheduled connector syncs without extra infra |
| Auth | Session cookie (login form) for UI; static API tokens (`Authorization: Bearer`) for API. Passwords hashed with argon2 | Small surface, adequate for internal tool |
| Container | Single multi-stage Docker image, distroless-ish final stage (`python:3.12-slim`), runs as non-root | Low footprint, standard |
| CI/CD | GitHub Actions → GitHub Container Registry (GHCR) | See §9 |

**Why SQLite as the default:** expected scale is thousands of assets and a handful of
concurrent internal users. SQLite in WAL mode handles this trivially, keeps the deployment to
one container + one volume, and makes backup a file copy. All queries must go through
SQLAlchemy so that `DATABASE_URL=postgresql+psycopg://...` works with zero code changes.
CI runs the test suite against **both** engines to guarantee this.

## 3. Repository layout

```
asset-manager/
├── PLAN.md                  # this file
├── README.md                # quickstart: run locally, run via docker
├── requirements.txt         # runtime deps (user-curated — respect it)
├── requirements-dev.txt     # pytest, ruff, etc.
├── VERSION                  # single line, e.g. 0.1.0 — drives releases (§9)
├── Dockerfile
├── docker-compose.yml       # app only; commented-out postgres service for those who want it
├── .github/workflows/
│   ├── ci.yml               # lint + tests on every push/PR
│   └── release.yml          # image build+push on version commits to main (§9)
├── alembic/                 # migrations
├── app/
│   ├── main.py              # FastAPI app factory, router mounting, startup (migrations, scheduler)
│   ├── config.py            # pydantic-settings; everything via env vars (§10)
│   ├── db.py                # engine/session; SQLite pragmas (WAL, foreign_keys=ON)
│   ├── models/              # SQLAlchemy models (§4)
│   ├── schemas/             # Pydantic request/response schemas
│   ├── api/                 # /api/v1 routers — assets, people, assignments, files, integrations, auth
│   ├── web/                 # UI routes (Jinja + HTMX partials)
│   ├── services/            # business logic shared by api/ and web/ — never duplicate logic in routers
│   ├── integrations/        # connector framework + jumpcloud.py, intune.py (§7)
│   ├── files.py             # upload validation & storage (§6)
│   └── audit.py             # audit log writer
├── templates/               # Jinja2 (base.html, pages, partials/)
├── static/                  # compiled tailwind css, logo, favicon
├── tailwind/                # tailwind source + config (build-time only)
└── tests/
```

**Rule for agents:** business logic lives in `app/services/`. API routers and web routes are
thin wrappers over the same service functions — this is what guarantees "the API can do
everything the UI can do."

## 4. Data model

All tables get `id` (integer PK), `created_at`, `updated_at`. Soft-delete assets
(`deleted_at`) — never hard-delete anything with history.

- **asset** — the core record. Fields: `asset_tag` (unique, human-facing, e.g. `IT-0042`),
  `serial_number` (unique, nullable), `name`, `category` (FK — the asset type), `status`
  (enum: `in_stock`, `assigned`, `in_repair`, `retired`, `disposed`, `lost`), `condition`
  (enum: `new`, `good`, `fair`, `poor`), `brand`, `model`, `purchase_date`, `cost`,
  `currency`, `warranty_expires`, `end_of_life_date`, `vendor` (FK, nullable), `location`
  (FK, nullable), `notes`, `custom_fields` (JSON — schema-less extras), `source`
  (`manual` | `jumpcloud` | `intune`), `external_id` (id in the source system, unique per
  source). Invoice PDFs attach via **attachment** with `doc_type=invoice`.
- **computer_detail** — 1:1 with asset, only for computer-type assets (laptop/desktop/
  server). Populated/refreshed by connector syncs (JumpCloud/Intune), read-only in the UI:
  `hostname`, `os`, `os_version`, `cpu`, `memory_gb`, `storage_gb`, `mac_addresses` (JSON),
  `agent_version`, `last_contact_at`, `raw` (JSON — full upstream payload for anything not
  mapped). Shown as a "System info" panel on the asset detail page.
- **category** — asset types. Seeded defaults: Laptop, Desktop, Monitor, Dock, Mobile
  Phone, Accessories, IT Infrastructure. Editable; each has an `is_computer` flag that
  controls whether `computer_detail` applies.
- **person** — assignees. `full_name`, `email` (unique), `contract_type` (enum: `full_time`,
  `part_time`, `contractor`, `co_op` — UI labels: Full Time, Part Time, Contractor, Co-op), `department`, `title`, `location` (FK, nullable),
  `notes`, `is_active`, `source`/`external_id` (people also sync from
  JumpCloud/Intune/Entra).
- **assignment** — asset↔person history. `asset_id`, `person_id`, `assigned_at`,
  `returned_at` (null = current), `assigned_by`, `note`. Exactly one open assignment per
  asset (enforce in service layer).
- **company** — the internal legal entities (inter-company use case). `name`, `notes`.
  Assets and licenses reference the owning company (`company_id`, nullable FK).
- **license** — IT software licensing. `software_name`, `company` (FK → company, the
  internal entity that holds it), `provider` (FK → vendor), `billing_cycle` (enum:
  `monthly`, `yearly`, `one_time`), `license_model` (enum: `per_user`, `per_license`),
  `seat_count` (nullable — number of users when `per_user`), `cost_per_user` (nullable),
  `total_cost`, `currency`, `renewal_date`, `status` (`active`, `cancelled`, `expired`),
  `notes`. Documents attach via **attachment**: exactly one `doc_type=agreement` PDF and
  any number of `doc_type=invoice` PDFs. (Per-seat person assignment is a v2 idea — v1
  tracks the count only.)
- **attachment** — polymorphic: `entity_type` (`asset` | `license`), `entity_id`,
  `filename`, `stored_path`, `content_type`, `size_bytes`, `sha256`, `kind`
  (`image` | `pdf`), `doc_type` (`photo` | `invoice` | `agreement` | `other`),
  `uploaded_by`.
- **location** — flat list (Office A, Storage, Remote). Referenced by assets and people.
- **vendor** — name, contact, URL. Doubles as license `provider`.
- **user** — app login accounts. `email`, `password_hash`, `role` (`admin` | `viewer`),
  `is_active`.
- **api_token** — `name`, `token_hash` (store hash only, show token once at creation),
  `role`, `last_used_at`, `expires_at` (nullable).
- **integration** — configured connector instances: `provider` (`jumpcloud` | `intune`),
  `enabled`, `settings` (JSON; secrets encrypted at rest with `SECRET_KEY` via Fernet),
  `sync_interval_minutes`, `last_sync_at`, `last_sync_status`.
- **sync_run** — history per integration: started/finished, status, counts
  (created/updated/skipped/errors), log text.
- **audit_log** — `actor` (user/token/system), `action`, `entity_type`, `entity_id`,
  `diff` (JSON before/after). Written by the service layer on every mutation.

## 5. API design

Mounted at `/api/v1`, OpenAPI docs at `/api/docs`. JSON everywhere; errors follow RFC 7807
(`application/problem+json`). List endpoints support `?page`, `?per_page` (default 50, max
200), `?sort`, and field filters; assets additionally get `?q=` full-text-ish search over
tag/serial/name/model/hostname and `?status=`, `?category=`, `?assigned_to=`, `?company=`;
licenses get `?q=` over name/provider plus `?billing_cycle=`, `?company=`,
`?renewing_before=`.

Core surface (CRUD unless noted):

```
POST   /api/v1/auth/login                      # session login (UI uses this too)
GET    /api/v1/assets                          # list/search/filter
POST   /api/v1/assets
GET    /api/v1/assets/{id}
PATCH  /api/v1/assets/{id}
DELETE /api/v1/assets/{id}                     # soft delete
POST   /api/v1/assets/{id}/assign              # {person_id, note} → closes any open assignment first? NO — 409 if already assigned
POST   /api/v1/assets/{id}/return              # closes open assignment, status → in_stock
GET    /api/v1/assets/{id}/history             # assignments + audit entries
POST   /api/v1/assets/{id}/attachments         # multipart upload (?doc_type=photo|invoice|other)
GET    /api/v1/attachments/{id}/download
DELETE /api/v1/attachments/{id}
GET/POST/PATCH/DELETE /api/v1/licenses         # IT software licensing
POST   /api/v1/licenses/{id}/attachments       # multipart upload (?doc_type=agreement|invoice)
GET/POST/PATCH/DELETE /api/v1/people, /categories, /locations, /vendors, /companies
GET    /api/v1/integrations
POST   /api/v1/integrations                    # configure a connector
POST   /api/v1/integrations/{id}/sync          # trigger sync now (202 + sync_run id)
GET    /api/v1/integrations/{id}/runs
GET    /api/v1/export/assets.csv               # also /export/licenses.csv
GET    /api/v1/healthz                         # unauthenticated liveness (also used by Docker HEALTHCHECK)
GET    /api/v1/stats                           # dashboard numbers
```

Auth: every `/api/v1/*` route (except `healthz` and `login`) requires a valid session cookie
**or** bearer token. `viewer` role gets read-only (405/403 on mutations). Rate limiting is
out of scope for v1.

## 6. File storage (images & PDFs)

- Accept only `image/png`, `image/jpeg`, `image/webp`, `application/pdf`. Validate by magic
  bytes (via content sniffing), not just the declared content type or extension.
- Max upload size: configurable, default 25 MB (`MAX_UPLOAD_MB`).
- Store as `/data/files/{entity_type}/{entity_id}/{uuid4}{ext}` (entity = asset or
  license); never trust the client filename for the
  path (keep original name only as DB metadata). Compute and store sha256.
- Generate a 400px thumbnail for images (Pillow) stored alongside as `{uuid4}.thumb.webp`;
  UI galleries use thumbnails, click-through serves the original.
- Downloads stream through the app (auth enforced) with correct `Content-Disposition`.
  PDFs render inline in the browser; also downloadable.

## 7. Integrations (JumpCloud, Intune, …)

A small connector framework, not one-off scripts:

```python
class Connector(Protocol):
    provider: str
    def test_connection(self, settings: dict) -> ConnResult
    def fetch_devices(self, settings: dict) -> Iterator[ExternalDevice]   # normalized dataclass
    def fetch_users(self, settings: dict) -> Iterator[ExternalUser]
```

- **Normalized intermediate types** (`ExternalDevice`, `ExternalUser`) decouple sync logic
  from provider APIs. Sync engine (one implementation, provider-agnostic) upserts by
  `(source, external_id)`, falling back to serial-number match to link an existing manual
  asset instead of duplicating it.
- **Sync is one-way (pull) and non-destructive:** devices that disappear upstream are flagged
  (`custom_fields.missing_upstream = true`), never auto-deleted. Synced fields update on each
  run; manual-only fields (cost, EOL date, assignment, attachments) are never touched.
  For computer-type assets the sync also upserts the `computer_detail` row (hostname, CPU,
  memory, storage, OS, MACs, last contact) and stores the full upstream payload in
  `computer_detail.raw`.
- **JumpCloud:** REST API v1/v2, `x-api-key` header. Devices from `/api/systems`
  (paginated), users from `/api/systemusers`. Map serial → asset match; hostname, OS/
  version, agent version, last contact → `computer_detail`; CPU, memory, storage, MACs
  and vendor/model enriched from the System Insights v2 endpoints (`system_info`,
  `disk_info`, `interface_details`). If System Insights is unavailable, devices still
  sync with base fields and the run log records a warning.
- **Intune:** Microsoft Graph via MSAL client-credentials flow (tenant id, client id, client
  secret; `DeviceManagementManagedDevices.Read.All`). Devices from
  `/v1.0/deviceManagement/managedDevices`, users from `/v1.0/users` if permitted.
- Scheduling: APScheduler job per enabled integration at its `sync_interval_minutes`
  (default 360); manual trigger via API/UI runs the same code path. Every run writes a
  `sync_run` row; failures never crash the app.
- Secrets in `integration.settings` are encrypted at rest (Fernet keyed off `SECRET_KEY`)
  and always masked in API responses and the UI.

## 8. UI — look, feel, and pages

Target aesthetic: **Supabase / Netbird / Twingate** — flat, calm, generous whitespace,
1px borders instead of shadows, one restrained accent color.

**Design tokens (Tailwind config):**
- Font: **Inter** (self-hosted woff2 in `static/`, no Google Fonts CDN). Mono: JetBrains Mono
  for asset tags/serials.
- Light mode default + dark mode via `class` strategy and a toggle (persisted in
  localStorage). Both must look intentional.
- Neutrals: Tailwind `zinc` scale. Page bg `zinc-50` (dark: `zinc-950`), cards white
  (dark: `zinc-900`), borders `zinc-200` (dark: `zinc-800`).
- Accent: emerald (`emerald-500` ≈ Supabase green) for primary buttons, active nav, focus
  rings. Status badges: assigned=blue, in_stock=emerald, in_repair=amber, retired=zinc,
  lost/disposed=red — all as soft badges (tinted bg, darker text), never saturated fills.
- Radius 8px on cards/inputs/buttons; no drop shadows except a subtle one on modals/popovers.
- Tables: full-width, `text-sm`, row hover `zinc-50/zinc-900`, column headers uppercase
  `text-xs text-zinc-500`.

**Layout:** fixed left sidebar (width ~230px; logo top, nav items with lucide icons, user
menu bottom) + top bar within content (page title, search, primary action button). Content
max-width ~1200px. Sidebar collapses to icons on small screens.

**Pages:**
1. **Dashboard** — stat cards (total assets, assigned, in stock, in repair, warranty or
   EOL within ≤ 60 days, license renewals due ≤ 60 days), assets-by-category bar list,
   recent activity feed (audit log).
2. **Assets** — the core table: tag, name, type, status badge, assignee, location,
   updated. Search-as-you-type (HTMX), filter pills, pagination. Row click → detail.
3. **Asset detail** — header (tag, name, status, quick actions: Assign / Return / Edit /
   Retire), two-column: left = properties list (brand, model, serial, cost, EOL, company,
   vendor…), right = tabs (History, Attachments, System info, Notes). System info tab only
   for computer types: read-only spec panel (hostname, CPU, memory, storage, OS, last
   contact) with a "synced from JumpCloud/Intune · <time>" caption. Attachments tab:
   thumbnail grid for images, file-row list for PDFs with doc-type badge (Invoice/Photo),
   drag-and-drop upload.
4. **People** — table (name, contract type, department, location, assigned-asset count);
   person detail shows their profile fields, notes, and current/past assets.
5. **Licenses** — table: software, provider, company, billing cycle badge
   (Monthly/Yearly), model (Per user × N / Per license), total cost, renewal date
   (amber when ≤ 60 days out). Detail page: properties, cost breakdown
   (cost/user × seats = total, computed live in the form), Agreement slot (single PDF)
   and Invoices list (many PDFs).
6. **Integrations** — connector cards (provider logo, status dot, last sync, next sync,
   Sync-now button), setup modal, sync-run history table with expandable logs.
7. **Settings** — categories/locations/vendors/companies management, app users, API
   tokens (create/revoke; token shown once), audit log viewer.
8. **Login** — centered card, logo, email/password. Clean, no clutter.

**HTMX conventions:** partial templates under `templates/partials/`; table
search/filter/pagination swap only the table body; modals via a single `#modal` outlet;
forms return partials with inline validation errors. Alpine.js only for purely client-side
state (dropdowns, dark-mode toggle, drag-drop highlight).

## 9. Docker & release pipeline

**Dockerfile (multi-stage):**
1. `node:20-alpine` stage — build Tailwind CSS only.
2. `python:3.12-slim` stage — install `requirements.txt` into a venv.
3. Final `python:3.12-slim` — copy venv, app, compiled CSS. Non-root user (uid 10001),
   `VOLUME /data`, `EXPOSE 8080`, `HEALTHCHECK` hitting `/api/v1/healthz`. Entrypoint runs
   `alembic upgrade head` then `uvicorn app.main:app --host 0.0.0.0 --port 8080`.
   Target final image ≤ ~200 MB.

**Release flow — "version commits to main" (as requested):**
- The repo has a `VERSION` file. A release = a commit to `main` that changes `VERSION`
  (e.g. bump to `0.2.0`).
- `.github/workflows/release.yml` triggers on `push` to `main` with `paths: [VERSION]`:
  1. Read `VERSION`; fail if a git tag `v{VERSION}` already exists.
  2. Run the full test matrix (SQLite + Postgres service container).
  3. Create and push git tag `v{VERSION}`.
  4. `docker buildx` multi-arch (`linux/amd64`, `linux/arm64`), push to GHCR as
     `ghcr.io/<org>/asset-manager:{VERSION}`, `:{major}.{minor}`, and `:latest`.
     Login via the built-in `GITHUB_TOKEN` (`packages: write` permission).
- `.github/workflows/ci.yml` runs ruff + pytest (both DB engines) on every push/PR; also
  builds the image (no push) to catch Dockerfile rot.

**docker-compose.yml** for end users: the app service with a named volume on `/data`, env
vars documented inline, and a commented-out `postgres:16-alpine` service + `DATABASE_URL`
for teams that prefer Postgres.

## 10. Configuration (env vars, all with sane defaults)

```
DATABASE_URL        default sqlite:////data/app.db
DATA_DIR            default /data          # files live in $DATA_DIR/files
SECRET_KEY          REQUIRED — sessions + Fernet encryption of integration secrets
BASE_URL            default http://localhost:8080
MAX_UPLOAD_MB       default 25
SESSION_TTL_HOURS   default 72
LOG_LEVEL           default info           # structured JSON logs to stdout
ADMIN_EMAIL / ADMIN_PASSWORD   # if set and no users exist, seed the first admin on startup
```

If `SECRET_KEY` is unset in production the app must refuse to start (auto-generate only in
dev mode). First-run with no users and no `ADMIN_*` vars → log a generated one-time admin
password to stdout.

## 11. Build order (phases — each ends green and runnable)

1. **Skeleton & persistence** — repo layout, config, DB setup with pragmas, all models,
   Alembic baseline, seed data, `healthz`, Dockerfile v1, CI workflow. *Done when:*
   `docker compose up` serves `/api/v1/healthz` and tests pass on SQLite + Postgres.
2. **Core API** — auth (sessions, tokens, roles), CRUD for assets, licenses, people,
   categories, locations, vendors, companies via service layer, assign/return with 409
   rules, audit log, CSV export, problem+json errors, pagination/filtering. *Done when:*
   full asset and license lifecycles are drivable via curl against OpenAPI docs, with
   tests.
3. **Files** — upload/validate/store/thumbnail/stream per §6, with tests (magic-byte
   rejection, size cap, auth on download).
4. **UI** — Tailwind pipeline, base layout + dark mode, then pages in §8 order. *Done when:*
   every API capability is reachable in the UI and it visually matches §8 tokens.
5. **Integrations** — connector framework, sync engine + tests (fixture JSON payloads, no
   live calls in CI), JumpCloud connector, Intune connector, scheduler, integrations UI.
6. **Release hardening** — release.yml end-to-end, README (quickstart, API examples, backup
   guidance: stop-copy-`/data`-start or `sqlite3 .backup`), non-root/file-permission checks,
   final image-size pass.

## 12. Quality bars

- Tests: pytest + httpx `TestClient`; service-layer and API tests are mandatory for every
  endpoint (happy path + auth failure + validation failure). Target ≥80% on `app/services`
  and `app/api`.
- Lint/format: ruff (rules: default + `I` for import sorting). CI-enforced.
- Every mutation writes an audit entry — treat a missing audit write as a bug.
- No secrets in logs, API responses, or templates. Integration secrets masked everywhere.
- All timestamps stored UTC (ISO 8601 in API), rendered in browser-local time in the UI.

---

## 13. v0.2 feature plan (approved 2026-07-16)

Six features, implemented and committed individually in this order. Rules from §1–§12 still
bind (service-layer logic, audit every mutation, problem+json, both themes, tests per
endpoint). Every schema change ships with an Alembic revision (production images exist).
New runtime deps this cycle: `pyotp` (TOTP), `qrcode` (enrollment QR) — flagged additions
to requirements.txt.

### 13.1 Rename "Licenses" → "Software" (UI label only)
Left-nav item, page titles, headings, buttons say **Software** (e.g. "New software",
"software licenses" in empty states). Routes (`/licenses`), API paths (`/api/v1/licenses`),
table names, and CSV export names stay unchanged — no data migration, no API break.

### 13.2 Admin portal
Replace the current Settings IA with two areas:
- **Account** (`/account`) — self-service, any role (see 13.3).
- **Admin** (`/admin`) — admin-only section in the sidebar (shown only to admins; all
  routes server-side guarded): tabs **Users**, **API tokens**, **Lookups**
  (categories/locations/vendors/companies), **Audit log**. `/settings` redirects to
  `/admin`. Integrations page stays at `/integrations` but its nav item moves under the
  Admin group visually.
- Users tab gains: create user (email, role, temp password), change role, deactivate/
  reactivate, **set new password** (admin enters a new temp password, shown once),
  **reset 2FA** (clears totp fields; becomes functional in 13.4). Admins cannot
  deactivate/demote themselves (409). All actions audited.

### 13.3 Account settings page
- `User.full_name` (nullable string, migration). Shown in sidebar user block and audit
  entries fall back to email.
- `/account`: update full name; change password (requires current password, argon2
  re-hash, audit entry, keep session); Security section shows 2FA status with
  enable/disable (13.4) and active session note. Viewer role has full access to
  their own account page.

### 13.4 TOTP 2FA
- Model: `User.totp_secret_encrypted` (Fernet via existing base helpers), `totp_enabled`
  bool default false, `totp_confirmed_at`. Migration.
- Enrollment (on /account): generate secret (pyotp.random_base32), render QR
  (otpauth:// URI, issuer "Asset Manager", account = email) as inline base64 PNG +
  manual-entry secret; user confirms with a valid 6-digit code → enabled (audit).
  Disable requires current password + valid code.
- Web login: password ok + totp_enabled → NO session; set signed, httponly "preauth"
  cookie (user id, purpose=totp, 5-min expiry) → redirect `/login/2fa` (code form).
  Valid code (pyotp verify, valid_window=1) → clear preauth, set session. Invalid → error
  banner, 3+ failures on one preauth cookie invalidates it (back to password step).
- API login: `POST /api/v1/auth/login` accepts optional `totp_code`; totp-enabled user
  without/with wrong code → 401 problem with detail "totp_required" / "totp_invalid".
  Bearer API tokens are unaffected by 2FA.
- Admin "reset 2FA" (13.2) clears the fields so a locked-out user can re-enroll after
  password login. Recovery codes: out of scope v0.2 (documented in README).

### 13.5 CSV imports (assets, people, software licenses)
- `GET /api/v1/import/{assets|people|licenses}/template.csv` — header row + one example
  row (comment-free, importable as-is after edit).
- `POST /api/v1/import/{assets|people|licenses}` — multipart CSV upload, admin-only.
  All-or-nothing: parse + validate every row via existing service/schema paths; any error
  → 422 problem with `errors: [{row, field, message}]`, nothing written; all valid → bulk
  create in one transaction, response `{created: N}`, single audit entry with count.
- Lookup columns accept **names** (category, location, vendor, company; person email for
  license nothing — licenses use company/provider names). Unknown lookup name → row error
  (no auto-create). Duplicate detection: asset_tag/serial/email conflicts → row error.
  Empty optional cells → NULL. Dates ISO (YYYY-MM-DD), cost plain decimal.
- Web UI: "Import CSV" button beside Export on Assets, People, Software list pages →
  modal with template download link, file input, and per-row error table on failure.
- Size cap: reuse MAX_UPLOAD_MB; row cap 5,000 per file (413/422 problem beyond).

### 13.6 Webhook notifications (n8n) + MS365 email scoping
- Model `webhook`: name, url (https required), `secret_encrypted` (optional; when set,
  deliveries signed `X-AssetManager-Signature: sha256=<HMAC-SHA256(secret, body)>`),
  `events` (JSON list), enabled, last_delivery_at, last_delivery_status. Model
  `webhook_delivery`: webhook_id, event, payload (JSON), attempts, status
  (success/failed), response_code, created_at. Keep last 200 per webhook (prune on write).
- Event catalog (start small): `asset.created`, `asset.assigned`, `asset.returned`,
  `person.created`, `license.renewal_due` (daily scheduler check, fires once per license
  per 60/30/7-day threshold), `sync.completed`, `sync.failed`, `import.completed`.
- Payload: `{event, timestamp, data: {…entity snapshot…}, app: "asset-manager",
  version}` — flat JSON n8n can consume directly.
- Delivery: emitted from service layer post-commit; executed in a daemon thread pool
  (no new infra), httpx POST, 10s timeout, 3 attempts with 5s/25s backoff, log to
  webhook_delivery. Failures never affect the originating request.
- Admin UI: Webhooks tab in /admin — CRUD, event checkboxes, "Send test event" button,
  delivery history (expandable rows). Secrets masked like integration settings.
- **MS365 SMTP OAuth**: scoping document only this cycle → `docs/ms365-email-scoping.md`
  (app-registration steps, Graph sendMail vs SMTP AUTH XOAUTH2 comparison, effort
  estimate, recommendation). No SMTP implementation in v0.2.

### 13.7 Release
All features land as individual commits with tests; VERSION → 0.2.0 on the final commit;
README updated (2FA, imports, webhooks, admin portal).

### 13.8 Retheme to the approved color palette (runs LAST, before release)
Palette (owner-approved, replaces the earlier blue-cyan set):
`#E0FBFC` (pale cyan) · `#C2DFE3` (light blue-gray) · `#9DB4C0` (cool gray-blue) ·
`#5C6B73` (slate) · `#253237` (gunmetal).
- Tailwind config gains a `brand` scale: 50 `#E0FBFC`, 100 `#C2DFE3`, 300 `#9DB4C0`,
  500 `#5C6B73`, 700 `#253237` are the raw palette hexes, plus **derived gap steps**
  (200/400/600, plain OKLCH midpoints of their neighbors, hue via shortest arc) — this
  palette already spans light→dark, so nothing darker needs inventing. The family is
  deliberately low-chroma (okC ≈ 0.02–0.03); derived steps stay inside that chroma
  envelope instead of saturating. Primary buttons and links use 600/700 with white text
  meeting WCAG AA (white on 600 = 8.62:1, white on 700 = 13.21:1); the light raw colors
  (50/100/300) are used for fills, tints, active-nav backgrounds, stat accents, and
  badges; 500 draws the light-mode focus ring (5.52:1 vs the white gap, ≥ 3:1 non-text).
- AA gates, all verified: 600 on white = 8.62:1, 700 on 50 = 12.18:1, 700 on 100
  = 9.41:1 (active nav text/bg), 300 on zinc-900 = 8.20:1 and 400 on zinc-900 = 5.27:1
  (dark-mode accents) — all ≥ 4.5:1; luminance strictly monotone 50→700.
- Light mode: page bg `brand-50` instead of zinc-50; cards stay white; borders take a
  subtle brand tint where zinc-200 is used today. Dark mode: keep zinc-900/950 surfaces,
  brand accents are brand-300/400 with brand-500/10 tint fills.
- All chrome (buttons, active nav, focus, toggles, login, "current" chips) app-wide
  including screens added in 13.2–13.6 uses the brand scale. **Semantic colors stay
  semantic:** status badges (assigned=blue, in_stock=emerald, in_repair=amber,
  retired=zinc, disposed/lost=red), contract badges, error/success banners keep their
  hues so meaning isn't lost.
- Rebuild static/css/app.css; verify both themes on every page.

---

## 14. v1.2.7 plan (approved 2026-08-22)

Two workstreams: **(A)** correctness + efficiency hardening, **(B)** AI integration
(OpenAI-compatible outbound provider) including the serial-based warranty/release-date
lookup. Rules from §1–§12 still bind; every phase ends green (ruff + pytest on SQLite
and Postgres). No new runtime deps: the AI client uses httpx + pydantic already present.

### 14A. Hardening

**A1 — Correctness**
1. Seed race on multi-worker first boot (`app/seed.py`): catch the unique-constraint
   `IntegrityError` (two workers racing the first-admin/category insert) and roll back.
2. Sync overlap guard (`app/scheduler.py:check_due_integrations`): skip integrations that
   already have a `running` sync run so an API-triggered sync can't overlap a scheduled one.
3. Connector HTTP hygiene: JumpCloud must not misclassify 429 as "endpoint disabled"
   (`_paged_array`); both connectors get bounded retry/backoff on 429/5xx.
4. Attachment/branding uploads transactional with the DB: delete staged files when the
   commit fails (no orphaned objects in storage).

**A2 — Efficiency**
1. Dashboard stats: collapse the per-status COUNTs and the 5-year EOL loop into GROUP BY
   queries (~16 → ~6 queries per render, `app/services/stats.py`).
2. Assets page: cache the 4 lookup lists + active-people list across HTMX swaps
   (in-process, TTL + invalidated on CRUD) so a filter keystroke stops re-querying them.
3. CSV import: preload lookup name-maps and duplicate-key sets with single `IN` queries
   instead of per-cell SELECTs (~30k queries → <10 on a max-size file).
4. One Alembic revision adding the missing filter indexes: asset.vendor_id/condition/
   end_of_life_date/warranty_expires; license.status/renewal_date/company_id/deleted_at;
   person.is_active/contract_type/location_id; webhook_delivery.event.
5. Admin webhooks tab: batch delivery history into one `WHERE webhook_id IN (...)` query.
6. Asset detail: stop loading the asset twice (route + history helper) and add
   `computer_detail` to the eager-load options.
7. Attachment download: drop the S3 `exists()` pre-check (one round trip saved).

**A3 — Robustness / cleanup**
1. License-renewal webhook deliveries move off the scheduler thread (submit to the
   webhook executor instead of blocking the daily job).
2. Due sync runs execute via a small bounded executor instead of sequentially in the
   scheduler thread.
3. Intune: reuse one MSAL application instance so the token cache survives between calls.
4. Dedup: one shared naive-UTC fixup helper, cached VERSION read, one `_check_unique_name`,
   one `_assigned_counts`, one provider-label source.

### 14B. AI integration (outbound, OpenAI-compatible, env-configured, non-streaming)

**B1 — Provider layer**
- Settings (`app/config.py`, S3-trio fail-fast pattern): `AI_ENABLED` (default false),
  `AI_BASE_URL` (scheme-less → https), `AI_API_KEY` (optional; local providers need none),
  `AI_MODEL` (required when enabled), `AI_TIMEOUT_SECONDS` (60), `AI_MAX_INPUT_CHARS`
  (20000), `AI_MAX_TOKENS` (1024).
- `app/services/ai.py`: httpx client, `POST {base}/chat/completions`, structured output via
  `response_format={"type":"json_object"}` + explicit JSON schema in the prompt, then
  pydantic-validated. Bounded retry on 429/5xx; errors mapped to problem+json. Secrets
  never logged. `is_configured()` for templates.
- `POST /api/v1/ai/test` (admin): trivial prompt → model, latency, ok. README documents the
  data-egress trade-off (pasted text + lookup names go to the provider).

**B2 — AI import helper**
- `POST /api/v1/ai/import-assistant` `{text}` → `{proposal}` with suggested asset fields
  (name/brand/model/serial/category/vendor/cost/currency/purchase_date/condition/notes)
  + `warnings`. Lookup names resolved against existing lookups; unmatched → suggestions,
  never auto-created.
- UI: "AI import" beside "Import CSV" on Assets → modal → editable review form → submits
  through the existing create path (validation/audit/webhooks/roles unchanged). Stateless.
- Audit: `ai_request` entry per generation. Tests with httpx MockTransport; no live calls.

**B5 — Warranty & release-date lookup (computers only)**
- B5.0: inspect `computer_detail.raw` payloads for warranty fields already synced
  (Intune hardware info); surface them without new network calls.
- B5.1: `app/integrations/warranty_base.py` — `WarrantyLookup` protocol + registry +
  `WarrantyResult`; brand detection (brand + serial heuristics); `apple_serial.py` offline
  decode (factory/year-week/model identifier → release year via apple_models tables);
  `apple_warranty.py` coverage endpoint (checkcoverage.apple.com, no key).
- B5.2: `dell_warranty.py` (TechDirect OAuth, `DELL_API_CLIENT_ID/SECRET` env pair),
  `lenovo_warranty.py`, `hp_warranty.py` (public endpoints). Mock-transport tests.
- B5.3: `app/services/warranty.py` — `lookup_asset_warranty` (proposal only, computer
  category + serial required) and `apply_warranty` (writes purchase_date/warranty_expires +
  `custom_fields.release_year`, audit `warranty_update`, webhook `asset.warranty_updated`).
  API: `POST /api/v1/assets/{id}/warranty/lookup` (any role) + `/warranty/apply` (admin).
  UI: System info tab button → proposal card → Apply (confirm-then-write, never
  auto-overwrites manual dates).
- B5.4: `POST /api/v1/ai/warranty-extract` `{text}` — LLM extracts the same structured
  proposal from pasted documents / unparseable vendor payloads. The LLM never performs the
  serial lookup itself.
- Guardrails: serial charset/length validation before any external call; date sanity
  checks; failures degrade to friendly messages; README notes serial egress to vendor
  endpoints and (for B5.4) the AI provider.

**B4 — Release**
`VERSION` → 1.2.7; README (AI config table, privacy note, OpenRouter/OpenAI/Ollama
examples, warranty lookup); docker-compose env comments.

Suggested-but-unselected extras (chat assistant, NL search, digests, lost-report matching)
remain parked for a later cycle.
