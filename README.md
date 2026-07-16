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
  manual data is never overwritten and nothing is auto-deleted.
- **CSV imports** — bulk-import assets, people, and software licenses with all-or-nothing
  validation and per-row error reports.
- **Webhook notifications** — JSON events for n8n or any endpoint (assets, people,
  renewals due, syncs, imports), optionally HMAC-signed, with retries and delivery
  history.
- **Security** — TOTP two-factor authentication, admin/viewer roles, self-service account
  page, admin portal (users, API tokens, lookups, audit log), full audit trail on every
  mutation.

Per-version changes live in the [GitHub releases](https://github.com/armtch-dev/asset-manager/releases).

## Quickstart (Docker Compose)

```sh
git clone https://github.com/armtch-dev/asset-manager.git
cd asset-manager
# Edit docker-compose.yml: set SECRET_KEY (e.g. `openssl rand -hex 32`)
docker compose up -d
```

The app is now at http://localhost:8080 (API docs at http://localhost:8080/api/docs).
Database migrations run automatically on startup. Set `ADMIN_EMAIL`/`ADMIN_PASSWORD` to
seed the first admin account; otherwise a one-time admin password is logged to stdout on
first run (`docker compose logs app`).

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
| `ADMIN_EMAIL` / `ADMIN_PASSWORD` | — | If set and no users exist, seed the first admin on startup. |
| `ENVIRONMENT` | `production` (image) / `development` (local) | Controls dev conveniences (schema bootstrap, auto secret). |
| `WEB_WORKERS` | `1` | Number of uvicorn workers in the container. |
| `UPDATE_CHECK` | `true` | Check GitHub Releases for a newer version and show it in the sidebar footer. Set `false` to disable (zero HTTP calls). |
| `UPDATE_CHECK_URL` | `https://api.github.com/repos/armtch-dev/asset-manager/releases/latest` | Releases endpoint to check. |
| `UPDATE_CHECK_TOKEN` | — | GitHub token sent as `Authorization: Bearer <token>`. The repo is private, so a read-only token (`Contents: Read`, or classic `repo`/`public_repo` scope) is required for the check to succeed; without it the footer shows no update indicator. |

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

Releases are driven by the `VERSION` file: commit a version bump (e.g. `0.1.0` → `0.2.0`)
to `main` and the release workflow will run the full test matrix (SQLite + Postgres),
create the git tag `v0.2.0`, and build & push a multi-arch image
(`linux/amd64`, `linux/arm64`) to:

- `ghcr.io/armtch-dev/asset-manager:0.2.0`
- `ghcr.io/armtch-dev/asset-manager:0.2`
- `ghcr.io/armtch-dev/asset-manager:latest`

The workflow fails early if the tag for the version already exists. Regular CI (`ruff` +
`pytest` on both database engines + a no-push Docker build) runs on every push and PR.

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
