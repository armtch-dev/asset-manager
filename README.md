# Asset Manager

A low-footprint, self-hosted IT asset management tool for internal company use. Track IT
assets (laptops, monitors, phones, licenses, network gear) through their lifecycle, assign
them to people with full history, attach photos and invoices, and sync device/user inventory
from directory & MDM services (JumpCloud, Microsoft Intune). Everything the UI can do is
available through a clean REST API. Ships as a single Docker container with SQLite by
default (Postgres optional) — one image, one volume, trivial backups. UI and API are served
by the same process on a single port (8080); there is no separate frontend service.

## Features

- **Asset lifecycle tracking** — statuses from in-stock through assigned, repair,
  retirement, and disposal; assignment history per person; auto-generated asset tags;
  bulk multi-select actions (status, category, location, delete) with guardrails around
  actively assigned assets.
- **Search, filters, exports** — filter assets by status, category, location, company,
  vendor, condition, source, brand, and assignee; CSV exports honor the active filters;
  25/50/100 rows per page.
- **Software license tracking** — per-user or per-license billing with computed totals,
  renewal-date warnings, agreement and invoice attachments.
- **People directory** — contract types, departments, locations, current and past assets.
- **File attachments** — photos, invoices, and agreements (magic-byte validated, with
  thumbnails).
- **Directory & MDM sync** — pull devices and users from JumpCloud (including Apple MDM
  enrichment for phones/tablets) and Microsoft Intune. One-way and non-destructive:
  manual data is never overwritten and nothing is auto-deleted. Any synced asset can be
  detached from its connector's device→user binding so its assignment is managed by hand.
- **CSV imports** — bulk-import assets, people, and software licenses with all-or-nothing
  validation and per-row error reports.
- **Webhook notifications** — JSON events for n8n or any endpoint (assets, people,
  renewals due, syncs, imports), optionally HMAC-signed, with retries and delivery
  history.
- **Security** — TOTP two-factor authentication, admin/viewer roles, self-service account
  page, admin portal (users, API tokens, webhooks, lost/stolen reports, lookups, audit
  log), full audit trail on every mutation.

Per-version changes live in the [GitHub releases](https://github.com/armtch-dev/asset-manager/releases).

## Quickstart (Docker Compose)

```sh
git clone https://github.com/armtch-dev/asset-manager.git
cd asset-manager
# Edit docker-compose.yml: set SECRET_KEY (e.g. `openssl rand -hex 32`)
docker compose up -d
```

The app is now at http://localhost:8080 (API docs at http://localhost:8080/api/docs).
Database migrations run automatically on startup. On first run (when no users exist yet)
the app creates an admin account and prints its **one-time password** to stdout — grab it
from `docker compose logs app`, sign in, and change it under **Account**. Set `ADMIN_EMAIL`
to control the admin's address (default `admin@localhost`).

To use Postgres instead of SQLite, uncomment the `db` service and the `DATABASE_URL` line
in `docker-compose.yml`.

## Quickstart (local development)

```sh
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

# Run the app (dev mode bootstraps the schema automatically):
uvicorn app.main:app --reload
# ...or manage the schema explicitly with migrations:
alembic upgrade head

# Lint and test:
ruff check app tests
pytest
```

By default dev mode uses `./data/app.db` (SQLite) and auto-generates a `SECRET_KEY`. To run
the test suite against Postgres as CI does, set
`TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/assets`.

## Configuration

All configuration is via environment variables (or a local `.env` file in development):

| Variable | Default | Description |
|---|---|---|
| `SECRET_KEY` | — (**required in production**) | Signs sessions and encrypts integration secrets (Fernet). Auto-generated in dev only; the app refuses to start in production without it. |
| `DATABASE_URL` | `sqlite:///$DATA_DIR/app.db` | Set `postgresql+psycopg://user:pass@host:5432/dbname` to use Postgres. |
| `DATA_DIR` | `/data` (image) / `./data` (dev) | SQLite database and uploaded files (`$DATA_DIR/files`) live here. |
| `BASE_URL` | `http://localhost:8080` | External base URL of the app. |
| `MAX_UPLOAD_MB` | `25` | Maximum attachment upload size. |
| `SESSION_TTL_HOURS` | `72` | UI session lifetime. |
| `LOG_LEVEL` | `info` | Log verbosity (structured logs to stdout). |
| `ADMIN_EMAIL` | `admin@localhost` | Email of the admin account created on first run (only when no users exist). Its password is always generated and logged once to stdout — see `docker compose logs app` — never taken from an environment variable. |
| `ALLOWED_HOSTS` | — (no restriction) | Comma-separated host allowlist. When set, requests whose `Host` header is not listed get a `400`. Entries may include a scheme/port/path (only the hostname is used, e.g. `https://assets.example.com`, `127.0.0.1:8901`); wildcards like `*.example.com` are supported. The port on the incoming request is ignored during matching. Leave empty to accept any host. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Reverse-proxy IP(s) trusted to set `X-Forwarded-Proto`/`X-Forwarded-Host`. uvicorn runs with `--proxy-headers`; set this to the proxy's IP (or `*` within a trusted network) so the app sees the real HTTPS scheme and host behind TLS termination. |
| `ENVIRONMENT` | `production` (image) / `development` (local) | Controls dev conveniences (schema bootstrap, auto secret). |
| `WEB_WORKERS` | `1` | Number of uvicorn workers in the container. |
| `UPDATE_CHECK` | `true` | Check GitHub Releases for a newer version and show it in the sidebar footer. Set `false` to disable (zero HTTP calls). |
| `UPDATE_CHECK_URL` | `https://api.github.com/repos/armtch-dev/asset-manager/releases/latest` | Releases endpoint to check. |
| `UPDATE_CHECK_TOKEN` | — | GitHub token sent as `Authorization: Bearer <token>`. The repo is private, so a read-only token (`Contents: Read`, or classic `repo`/`public_repo` scope) is required for the check to succeed; without it the footer shows no update indicator. |
| `ASSET_TAG_PREFIX` | `AT` | Prefix for auto-generated asset tags (`AT-1A2B3C4D`). 1-8 alphanumeric characters, uppercased; invalid values fall back to `AT`. Existing tags are never rewritten. |
| `ORG_NAME` | — | Organization name shown on the public QR "found device" page and print labels when an asset has no company set. Empty falls back to a generic "its registered owner". |
| `S3_BUCKET` | — (local disk) | Bucket for attachment storage. Set together with `S3_ACCESS_KEY_ID` and `S3_SECRET_ACCESS_KEY` to store uploads in S3-compatible object storage instead of `$DATA_DIR/files`. |
| `S3_ACCESS_KEY_ID` | — | Access key (Backblaze B2: the application key ID). |
| `S3_SECRET_ACCESS_KEY` | — | Secret key (Backblaze B2: the application key). |
| `S3_ENDPOINT_URL` | — (AWS S3) | S3 API endpoint. Optional for AWS S3; **required** for any other provider, e.g. `https://s3.us-west-004.backblazeb2.com` for Backblaze B2. |
| `S3_REGION` | — | Region name, e.g. `us-west-004`. Optional for most S3-compatible providers. |
| `S3_PREFIX` | — (bucket root) | Key prefix for all objects, e.g. `assets` stores `assets/asset/12/<uuid>.png`. Useful for sharing one bucket across apps. |

> **Warning:** Rotating `SECRET_KEY` breaks decryption of everything encrypted with the old
> one, since the Fernet key used for integration settings, webhook secrets, and users' TOTP
> secrets is derived from it. After a rotation, integrations must be reconfigured and webhook
> secrets re-entered, and every user with 2FA enabled is locked out until an admin resets
> their 2FA.

### S3 / Backblaze B2 attachment storage

Attachments (photos, invoices, agreements) live on local disk under `$DATA_DIR/files` by
default. Setting `S3_BUCKET`, `S3_ACCESS_KEY_ID` and `S3_SECRET_ACCESS_KEY` switches them
to any S3-compatible object store — AWS S3, Backblaze B2, MinIO, Wasabi. All three must be
set together: a partial configuration makes the app refuse to start rather than silently
keep writing to disk.

For Backblaze B2, use the bucket's S3-compatible endpoint (shown in the B2 bucket details)
and an application key scoped to that bucket:

```
S3_BUCKET=my-asset-attachments
S3_ENDPOINT_URL=https://s3.us-west-004.backblazeb2.com
S3_REGION=us-west-004
S3_ACCESS_KEY_ID=0045f1a2b3c4d5e0000000001
S3_SECRET_ACCESS_KEY=K004xxxxxxxxxxxxxxxxxxxxxxxxxxx
# Optional: keep everything under one prefix
S3_PREFIX=asset-manager
```

The **bucket can (and should) stay private**: downloads and thumbnails are streamed through
the app itself, behind the same authentication as everything else, so no object is ever
exposed via a public bucket or pre-signed URL. The database keeps the same relative keys in
either mode (`asset/12/<uuid>.png`), so one database works against either backend.

> **Note:** switching backends does **not** migrate existing files. Copy `$DATA_DIR/files`
> into the bucket (preserving the relative paths, plus `S3_PREFIX` if set) before enabling
> S3 — e.g. `rclone copy /data/files remote:my-asset-attachments/asset-manager` — otherwise
> attachments uploaded under the old backend return 404. The same applies in reverse.

### Behind a reverse proxy

When the app runs behind a reverse proxy that terminates TLS (nginx, Caddy, Traefik),
set three variables so links, the Secure cookie flag, and host validation all work:

- `BASE_URL` — the public HTTPS URL, e.g. `https://assets.example.com`.
- `ALLOWED_HOSTS` — the public domain(s), e.g. `assets.example.com`.
- `FORWARDED_ALLOW_IPS` — the proxy's IP, or `*` if the app is only reachable from a
  trusted network. This lets uvicorn honor the proxy's `X-Forwarded-Proto`/`-Host`
  headers so the app knows it is being served over HTTPS.

## API authentication

Log in to get a session cookie, or use a static API token (create one under Settings → API
tokens; it is shown once) as a bearer token:

```sh
# Session login (cookie-based):
curl -c cookies.txt -X POST http://localhost:8080/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email": "admin@example.com", "password": "your-password"}'
curl -b cookies.txt http://localhost:8080/api/v1/assets

# Bearer token:
curl -H 'Authorization: Bearer <your-api-token>' http://localhost:8080/api/v1/assets

# Create an asset:
curl -H 'Authorization: Bearer <your-api-token>' \
  -H 'Content-Type: application/json' \
  -X POST http://localhost:8080/api/v1/assets \
  -d '{"asset_tag": "IT-0042", "name": "MacBook Pro 14", "category_id": 1}'
```

Full interactive API documentation: http://localhost:8080/api/docs

## Releases

Releases are built locally and pushed to GHCR (there is no CI pipeline):

```sh
# one-time: grant the gh token permission to push packages
gh auth refresh -h github.com -s write:packages

# release the version in ./VERSION
./scripts/release.sh
```

The script refuses to run on a dirty tree or an already-tagged version, runs `ruff` +
`pytest`, builds the multi-arch image (`linux/amd64`, `linux/arm64`) with Docker buildx,
pushes `ghcr.io/armtch-dev/asset-manager:{VERSION}`, `:{major.minor}`, and `:latest`,
then creates the `v{VERSION}` git tag and a GitHub release with generated notes.
To cut a release: bump `VERSION`, commit, push, run the script.

## Backups (SQLite)

Everything lives on the `/data` volume: the SQLite database (`/data/app.db`) and uploaded
files (`/data/files`). Two safe options:

```sh
# Option 1: online backup with sqlite3 (no downtime):
docker compose exec app python -c \
  "import sqlite3; sqlite3.connect('/data/app.db').execute(\"VACUUM INTO '/data/backup.db'\")"
docker compose cp app:/data/backup.db ./backup.db

# Option 2: stop, copy the volume, start:
docker compose stop app
docker run --rm -v asset-manager_asset_data:/data -v "$PWD":/backup alpine \
  tar czf /backup/asset-data-backup.tar.gz -C /data .
docker compose start app
```

If you use `sqlite3` directly on the host, prefer `sqlite3 /data/app.db ".backup backup.db"`
over copying the file while the app is running. Remember to back up `/data/files` too —
attachments are on disk, not in the database.

For Postgres, use standard `pg_dump` tooling.
