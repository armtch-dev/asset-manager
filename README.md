# Asset Manager

A low-footprint, self-hosted IT asset management tool for internal company use. Track IT
assets (laptops, monitors, phones, licenses, network gear) through their lifecycle, assign
them to people with full history, attach photos and invoices, and sync device/user inventory
from directory & MDM services (JumpCloud, Microsoft Intune). Everything the UI can do is
available through a clean REST API. Ships as a single Docker container with SQLite by
default (Postgres optional) — one image, one volume, trivial backups. UI and API are served
by the same process on a single port (8080); there is no separate frontend service.

Since v0.3.0:

- **Bulk actions** — multi-select assets to change status, category, or location, or
  soft-delete them, with guardrails around actively assigned assets.
- **Richer filtering** — filter assets by location, company, vendor, condition, source,
  and brand; CSV exports honor the active filters; choose 25/50/100 rows per page.
- **Mobile device sync** — JumpCloud Apple MDM enrichment supplies model names,
  capacity, and Wi-Fi MACs for phones/tablets (requires MDM read scope on the API key).
- **Performance** — query indexes, an efficient sync engine, and multi-worker-safe
  scheduling.

Since v0.2.0:

- **TOTP two-factor authentication** — users enroll from their account page (QR or manual
  key); login becomes a two-step flow. Admins can reset 2FA for locked-out users from the
  admin portal. API logins send `totp_code` alongside credentials; bearer tokens are
  unaffected.
- **Account page** (`/account`) — display name, self-service password change, 2FA setup.
- **Admin portal** (`/admin`) — user management (roles, deactivation, password set,
  2FA reset), API tokens, lookup tables, audit log, and webhooks.
- **CSV imports** — bulk-import assets, people, and software licenses. Download a template
  from the import dialog on each list page; imports are all-or-nothing with per-row
  validation errors. Also via `POST /api/v1/import/{assets|people|licenses}`.
- **Webhook notifications** — point them at n8n (or anything that accepts JSON). Events:
  asset created/assigned/returned, person created, license renewals due (60/30/7 days),
  sync completed/failed, import completed. Optional HMAC-SHA256 signing via the
  `X-AssetManager-Signature` header; deliveries retry 3× and keep a per-webhook history.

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
