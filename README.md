<p align="center">
  <img src="static/logo.png" alt="Asset Manager logo" width="96">
</p>

<h1 align="center">Asset Manager</h1>

<p align="center">A low-footprint, self-hosted IT asset management tool.</p>

<p align="center">
  <a href="LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-blue.svg"></a>
</p>

Track IT assets (laptops, monitors, phones, licenses, network gear) through their lifecycle,
assign them to people with full history, attach photos and invoices, and sync device/user
inventory from directory & MDM services (JumpCloud, Microsoft Intune). Everything the UI can
do is available through a clean REST API. Ships as a single Docker container with SQLite by
default (Postgres optional) — one image, one volume, trivial backups. UI and API are served
by the same process on a single port (8080); there is no separate frontend service.

<table>
  <tr>
    <td><img src="docs/screenshots/dashboard.png" alt="Dashboard" width="400"></td>
    <td><img src="docs/screenshots/dashboard-dark.png" alt="Dashboard, dark theme" width="400"></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/assets.png" alt="Asset list with customizable columns" width="400"></td>
    <td><img src="docs/screenshots/asset-detail.png" alt="Asset detail with attachments" width="400"></td>
  </tr>
</table>
<p><em>Screenshots use demo data.</em></p>

## Features

- **Asset lifecycle tracking** — statuses from in-stock through assigned, repair,
  retirement, and disposal; assignment history per person; auto-generated asset tags;
  direct reassignment; bulk multi-select actions (status, category, location, delete) with
  guardrails around actively assigned assets.
- **Dashboard** — EOL forecast and a needs-attention view over rolling 90-day windows.
- **Search, filters, exports** — filter assets by status, category, location, company,
  vendor, condition, source, brand, and assignee; customizable table columns with
  column-aware CSV export; 25/50/100 rows per page. Export CSV uses the current filters
  across all pages, not just checked rows. Asset exports always include the asset tag.
- **Software license tracking** — per-user or per-license billing with computed totals,
  renewal-date warnings, agreement and invoice attachments.
- **People directory** — contract types, departments, locations, current and past assets.
- **File attachments** — photos, invoices, and agreements (magic-byte validated, with
  thumbnails and in-app previews); optional S3/Backblaze B2 storage with an in-app health
  warning if the backend is unreachable.
- **QR asset labels** — printable labels with a public "found device" lookup page, an
  optional per-instance uploaded logo, selectable dot styles, and an inverted color mode.
- **Directory & MDM sync** — pull devices and users from JumpCloud (including Apple MDM
  enrichment for phones/tablets) and Microsoft Intune. Sync refreshes directory and hardware
  fields, preserves local purchase records and never auto-deletes inventory. See
  [JumpCloud sync safeguards](#jumpcloud-sync-safeguards) before changing credentials.
- **CSV imports** — bulk-import assets, people, and software licenses with all-or-nothing
  validation and per-row error reports.
- **Webhook notifications** — JSON events for n8n or any endpoint (assets, people,
  renewals due, syncs, imports), optionally HMAC-signed, with retries and delivery
  history.
- **Warranty & release-date lookup** — for computer-type assets: serial-based
  vendor lookups (Apple coverage API + offline serial decode, Dell TechDirect,
  Lenovo), warranty fields already synced from MDM connectors, and an AI
  extractor for pasted vendor documents. Confirm-then-write: lookups never
  modify an asset until you apply them.
- **AI import helper** — paste an invoice or purchase confirmation and get a
  reviewed, editable asset draft. Powered by any OpenAI-compatible LLM API
  (OpenRouter, OpenAI, Ollama, vLLM, ...), off by default.
- **Security** — TOTP two-factor authentication, admin/viewer roles, self-service account
  page, admin portal (users, API tokens, webhooks, lost/stolen reports with notes, lookups,
  audit log), full audit trail on every mutation.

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
| `SESSION_TTL_HOURS` | `72` | UI session lifetime. Sessions are also invalidated whenever the container restarts. |
| `LOG_LEVEL` | `info` | Log verbosity (structured logs to stdout). |
| `ADMIN_EMAIL` | `admin@localhost` | Email of the admin account created on first run (only when no users exist). Its password is always generated and logged once to stdout, never taken from an environment variable. |
| `ALLOWED_HOSTS` | — (no restriction) | Comma-separated host allowlist. Requests whose `Host` header isn't listed get a `400`. Entries may include a scheme/port/path (only the hostname is used); wildcards like `*.example.com` are supported. Leave empty to accept any host. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Trusted proxy IPs for Uvicorn's `X-Forwarded-Proto` and `X-Forwarded-For` processing. The proxy must preserve the public `Host` header. |
| `ENVIRONMENT` | `production` (image) / `development` (local) | Controls dev conveniences (schema bootstrap, auto secret). |
| `WEB_WORKERS` | `1` | Number of uvicorn workers in the container. |
| `UPDATE_CHECK` | `true` | Check GitHub Releases for a newer version and show it in the sidebar footer. Set `false` to disable (zero HTTP calls). |
| `UPDATE_CHECK_URL` | `https://api.github.com/repos/armtch-dev/asset-manager/releases/latest` | Releases endpoint to check. |
| `ASSET_TAG_PREFIX` | `AT` | Prefix for auto-generated asset tags (`AT-1A2B3C4D`). 1-8 alphanumeric characters, uppercased; invalid values fall back to `AT`. Existing tags are never rewritten. |
| `ORG_NAME` | — | Organization name shown on the public QR "found device" page and print labels when an asset has no company set. If neither is set, the public page omits the ownership line. |
| `MCP_ENABLED` | `false` | Serve the built-in [MCP](#mcp-connector) connector at `/mcp`, plus the OAuth endpoints that let claude.ai / Claude Desktop sign in to it. Off by default; when off all of those paths 404. Every request needs credentials — an OAuth sign-in or an API token — and the role behind them decides read-only (viewer) vs. read-write (admin). |
| `S3_BUCKET` | — (local disk) | Bucket for attachment storage. Set together with `S3_ACCESS_KEY_ID` and `S3_SECRET_ACCESS_KEY` to store uploads in S3-compatible object storage instead of `$DATA_DIR/files`. |
| `S3_ACCESS_KEY_ID` | — | Access key (Backblaze B2: the application key ID). |
| `S3_SECRET_ACCESS_KEY` | — | Secret key (Backblaze B2: the application key). |
| `S3_ENDPOINT_URL` | — (AWS S3) | S3 API endpoint. Optional for AWS S3; **required** for any other provider, e.g. `https://s3.us-west-004.backblazeb2.com` for Backblaze B2. A bare host is assumed to be `https://`. |
| `S3_REGION` | — | Region name, e.g. `us-west-004`. Optional for most S3-compatible providers. |
| `S3_PREFIX` | — (bucket root) | Key prefix for all objects, e.g. `assets` stores `assets/asset/12/<uuid>.png`. Useful for sharing one bucket across apps. |
| `AI_ENABLED` | `false` | Enable AI features (AI import helper, warranty-text extraction). Off by default; when on, `AI_BASE_URL` and `AI_MODEL` are required. |
| `AI_BASE_URL` | — | OpenAI-compatible chat API base URL: `https://openrouter.ai/api/v1`, `https://api.openai.com/v1`, `http://localhost:11434/v1` (Ollama). Scheme-less values get `https://`. |
| `AI_API_KEY` | — | Provider API key. Optional — leave empty for providers without auth (e.g. a local Ollama). Never logged. |
| `AI_MODEL` | — | Model name, e.g. `openrouter/anthropic/claude-sonnet-4`, `gpt-4o-mini`, `llama3.1`. |
| `AI_TIMEOUT_SECONDS` | `60` | Per-request provider timeout. |
| `AI_MAX_INPUT_CHARS` | `20000` | Hard cap on submitted text per AI request. |
| `AI_MAX_TOKENS` | `1024` | Response length cap. |
| `DELL_API_CLIENT_ID` | — | Dell TechDirect OAuth client id for the Dell warranty lookup. Set both together or neither. |
| `DELL_API_CLIENT_SECRET` | — | Dell TechDirect OAuth client secret (see above). |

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

```
S3_BUCKET=my-asset-attachments
S3_ENDPOINT_URL=https://s3.us-west-004.backblazeb2.com
S3_REGION=us-west-004
S3_ACCESS_KEY_ID=0045f1a2b3c4d5e0000000001
S3_SECRET_ACCESS_KEY=K004xxxxxxxxxxxxxxxxxxxxxxxxxxx
S3_PREFIX=asset-manager
```

The bucket can (and should) stay private: downloads and thumbnails are streamed through the
app itself, behind the same authentication as everything else, so no object is ever exposed
via a public bucket or pre-signed URL. The database keeps the same relative keys in either
mode (`asset/12/<uuid>.png`), so one database works against either backend. If the storage
backend becomes unreachable, the app shows an in-app health warning rather than failing
silently.

> **Note:** switching backends does **not** migrate existing files. Copy `$DATA_DIR/files`
> into the bucket (preserving the relative paths, plus `S3_PREFIX` if set) before enabling
> S3 — e.g. `rclone copy /data/files remote:my-asset-attachments/asset-manager` — otherwise
> attachments uploaded under the old backend return 404. The same applies in reverse.

### AI features

Two AI features are built in, both powered by any **OpenAI-compatible** chat API — no
vendor SDK, just HTTP:

- **AI import** (Assets → *AI import*): paste an invoice, purchase confirmation or email
  and get an editable asset draft. Lookup fields (category, vendor) are resolved against
  your existing lists — unknown names become warnings, never new records.
- **Warranty-text extraction** (asset detail → System info → *Paste details*): extract
  purchase/warranty dates from a vendor's warranty page or coverage email.

Configuration examples:

```yaml
# OpenRouter
AI_ENABLED: "true"
AI_BASE_URL: https://openrouter.ai/api/v1
AI_API_KEY: sk-or-v1-...
AI_MODEL: openrouter/anthropic/claude-sonnet-4

# OpenAI
AI_BASE_URL: https://api.openai.com/v1
AI_MODEL: gpt-4o-mini

# Self-hosted Ollama (no key, data stays on your network)
AI_BASE_URL: http://localhost:11434/v1
AI_MODEL: llama3.1
```

Admin endpoint: `POST /api/v1/ai/test` verifies the provider/model/key pairing.

> **Privacy:** everything you submit to an AI feature (pasted text, lookup names) is sent
> to the configured provider. AI is **off by default** and no call is ever made while it
> is disabled. For sensitive inventories, point `AI_BASE_URL` at a self-hosted model
> (Ollama, vLLM) — nothing in the app requires a hosted provider.

### Warranty & release-date lookup

On the **System info** tab of any computer-type asset, *Look up* builds a proposal from
every source available — nothing is written until you click *Apply*:

- **Apple** — the public coverage endpoint (purchase date, coverage end, status) plus an
  offline serial decode for the manufacture year (pre-2021 serials only; randomized
  serials are reported as unknown rather than guessed).
- **Dell** — TechDirect (set `DELL_API_CLIENT_ID`/`DELL_API_CLIENT_SECRET`).
- **Lenovo** — the public pcsupport.lenovo.com lookup.
- **Already-synced data** — warranty/purchase dates carried in `computer_detail.raw` by
  your MDM connector surface with zero extra network calls.
- **Paste details** — the AI extractor above, for any other vendor's documents (HP has
  no public API).

Applied changes write `purchase_date`, `warranty_expires` and `custom_fields.release_year`,
produce an audit entry, and emit an `asset.warranty_updated` webhook event. Lookups send
the asset's serial number to the vendor endpoint (and pasted text to the AI provider, if
used).

### Behind a reverse proxy

When the app runs behind a reverse proxy that terminates TLS (nginx, Caddy, Traefik),
set three variables so links, the Secure cookie flag, and host validation all work:

- `BASE_URL` — the public HTTPS URL, e.g. `https://assets.example.com`.
- `ALLOWED_HOSTS` — the public domain(s), e.g. `assets.example.com`.
- `FORWARDED_ALLOW_IPS` — the trusted proxy IPs. Uvicorn uses `X-Forwarded-Proto` for the
  scheme, not `X-Forwarded-Host` for the hostname. Preserve the public `Host` header.

### JumpCloud sync safeguards

- Use **one JumpCloud integration** and one single-organization API key for the US console.
  Under **Integrations → Edit**, enter the key once. Sync, Assets and software reports share it.
  No organization lookup, organization ID, separate connection or environment variable is needed.
  Multi-tenant administrator keys that require an organization header are not supported.
- Rotate credentials on the existing integration, not by deleting and recreating it. Use a key
  from the **same organization**: the app cannot prove that a replacement key belongs to it.
  Existing register links and approval decisions retain their internal keys across upgrades.
  Multiple configurations, even disabled ones, block sync until reviewed.
- Missing totals, duplicate IDs, truncated core pages or the disappearance of at least half of
  previously present devices stop the run before inventory writes. Check permissions and scope
  before retrying. A legitimate large removal also triggers this guard. Optional enrichment
  failures appear as warnings in the admin log; last-known hardware may be stale.
- Without local approvals, only an explicitly active, unsuspended primary user in the current snapshot can receive an
  in-stock asset automatically. Direct access alone is not custody. Returning a JumpCloud asset
  pauses automatic assignment until an admin chooses **Re-attach**. Keep the
  `assignment_sync_ignored` flag when replacing custom fields via API.
- On the asset detail page, **Mark as shared** prevents automatic assignment and suppresses
  expected multi-user binding warnings. It does not return equipment or change the custodian.
  **Stop sharing** restores normal rules without undoing a separate Detach. Admin API:
  POST `/api/v1/assets/{id}/shared` with `{"shared": true}` or `{"shared": false}`.
- JumpCloud can fill missing serials and update email by stable user ID. Conflicting identities
  are skipped for review. Manually adopted names, models and categories are preserved. Devices
  without a category signal start as Unclassified instead of being assumed to be laptops.
- Viewers can see run status and counts, but detailed run logs are admin-only. An optional
  `summary` in run responses and sync webhooks separates complete, partial and failed reads.
  A successful run with partial quality committed its usable data; check the module breakdown
  and administrator log before relying on it. Run `alembic upgrade head` for local installs.
- **Back up before upgrading.** The next successful refresh of a JumpCloud device replaces
  its stored raw snapshot with selected identity and warranty inputs. Other raw fields will
  not be retained. This does not remove local notes, purchase records or attachments.

### JumpCloud identity conflicts

After a successful sync, admins can open **Integrations → Review identity conflicts** or use
**Dashboard → Needs attention**. Groups are built from the latest inventory, not old log entries.
A group can contain several systems and one or more local assets. Confirm the hardware in
JumpCloud or on the device; the most recent contact alone does not prove identity.

- **Set primary** selects one enrollment for an existing JumpCloud asset when all candidates
  agree on its serial and no stronger evidence conflicts. This immediately changes the local
  system link if necessary. The next sync refreshes from that system only. Other candidates
  are historical while this decision applies. No upstream record is changed or deleted.
- **Keep separate** is available for already-linked assets with distinct serials and a shared
  hardware UUID. The exception applies only to the reviewed group. It cannot merge devices.
- **Reopen conflict** suspends the exception, not the link itself. To reverse a relink, reopen
  and explicitly select the previous system. Each decision requires a reason and is audited.
- Changed identity evidence requires fresh review. Missing Insights evidence pauses the affected
  comparisons. Resolve unsafe or unlinked duplicates in JumpCloud. These decisions do not
  authorize automatic handovers, override manual fields or resolve independent MDM ambiguity.

Admin API: GET `/api/v1/integrations/{id}/conflicts`. POST to the same path plus
`/{conflict_id}` with the signed `token`, `reason` and `action` (`primary`, `separate` or `reopen`).
Include `primary_id` only for a primary decision. Tokens expire after 15 minutes. Refresh after
any changes. Back up before migrating. Downgrading removes review state, not audit history,
asset links or previously applied changes.

### JumpCloud Assets preview (optional)

Admins can compare the JumpCloud Assets register with local records without importing or
changing anything. This is a separate, on-demand read, not part of scheduled sync.

1. Run migrations and check that the existing key has JumpCloud Assets read access
   (see `assets.readonly` in v2).
2. **Edit → Enable asset register preview → Save changes**, then **Check access**.
   An empty result is different from an inaccessible, unsupported or incomplete response.
3. Open **Compare asset register**. Choose devices, accessories or locations. Filter results
   by match state. **Check system** refreshes only a single remote summary; **History** shows
   remote event types and dates, not notes. **Export all CSV** runs a fresh comparison of the
   entire chosen kind, not just visible rows.

Admin API: set the boolean `settings.assets_preview` to true (settings updates replace the full
object). GET `/api/v1/integrations/{id}/register?kind=devices`, substituting `accessories` or
`locations` as needed. The same prefix supports `/register/capabilities`, `/register/export.csv`,
`/register/systems/{system_id}` and `/register/{kind}/{record_id}/history`.

The preview matches recognized labels across case and spacing differences. Duplicate labels
are skipped and listed above the results. With no unique matches, the preview compares IDs only.
Ambiguous names or serial numbers block approvals, not the preview. The preview does not
infer physical custody from access, turn serial matches into links, or automatically backfill
legacy IDs. A local-only system is not proof a physical asset is missing. Unsupported custom
labels need a mapping review. Preview itself never changes inventory.

### Local register approvals (off by default)

After comparing two previews against known inventory, an admin
can select **Edit → Allow local approvals** on a JumpCloud integration with preview enabled.
This is separate from the scheduled sync switch. With approvals on, **even the primary user
is only a suggestion**. Use the normal handover workflow for assignments. Turning approvals
off restores the normal primary-user policy unless an asset is detached.

1. Open **Compare asset register → Review**. Link an existing local record before accepting
   fields. For a new accessory, choose **Import accessory** to create an in-stock item with a
   generated tag. Unlinking removes the register mapping, not the local asset or directory link.
2. Review the local and proposed values. Cost and currency change together. Purchase and
   warranty dates require separate decisions. Deployment date only fills a blank
   `custom_fields.deployed_date`. Map a register location to an existing local location first.
3. Choose **Apply locally**, **Reject this value**, **Ignore until changed** or **Keep local value**.
   A rejection or ignore applies to that proposal only; a pin persists when the register value
   changes. **Reopen review** removes the decision. Each action needs a reason. Reasons are
   recorded in the audit log; do not include secrets. No decision writes to JumpCloud.

API: set `assets_preview` and `assets_approvals` to true in the integration settings. GET
`/api/v1/integrations/{id}/register/{kind}/{record_id}/review`. Use an available field and action
from `choices`, then POST to the same record's `/decisions` endpoint, e.g.:

~~~json
{"field":"cost","action":"accept","token":"<review token>","reason":"Matched supplier invoice"}
~~~

For a link, use `field: link`, `action: link` and a numeric `target_id` from `targets`. Only the server
reads proposed values. Reviews expire after 15 minutes and must be reopened after each decision
or conflict (HTTP 409). Both review and confirmation fetch fresh register data. The optional
`register.decided` webhook sends identifiers and decision metadata only after commit.
Back up before running `alembic upgrade head`. Downgrading the decision migration removes the
current decision state, including pins, but does not undo applied changes or erase audit history.

### JumpCloud fleet observations (optional)

Run `alembic upgrade head` before starting the updated app. In **Integrations → Edit →
Optional device information**, choose the data to collect. All three options are off by default.
The corresponding API settings are booleans:

- `fleet_hardware`: battery condition, cycles and capacity retention (not charge), chassis,
  Azure VM size, OS version/build, uptime, physical and boot storage, and a count/sample of
  reported Windows KB hotfixes. This is not a missing-patch or support-lifecycle assessment.
- `fleet_apple`: enrollment, supervision, build, model and capacity from the existing Apple MDM
  sweep. Sync summaries show the earliest reported APNs certificate and enrollment token expiry.
  Ambiguous device matches are skipped. Phone and SIM identifiers are not stored as observations.
- `fleet_security`: encryption and protection status, Secure Boot, macOS system integrity and
  selected Windows security indicators. FileVault and passcode compliance require Apple details
  as well. These device-level security observations are admin-only; no recovery keys are fetched.

Additional System Insights reads run during normal sync, at most once per configured interval
when complete (`fleet_interval_hours`: 1–168, default 24). The extra HTTP budget includes retries
(`fleet_request_limit`: 1–1,000, default 100). It excludes existing inventory/MDM calls. An
incomplete refresh retries on the next sync, rotating deferred reads when the budget runs out.
A limit too small to read a complete source cannot produce a reliable aggregate. Increase the
limit or turn off modules you don't need. Apple observations use the regular MDM cadence.

Open **Assets → device → System info** or GET `/api/v1/assets/{id}/fleet` or `/fleet.csv` under
the same asset. Observed means the source supplied a collection time; fetched means only the
fetch time is known. A reading older than seven days or from a missing system is stale.
Unavailable/not reported can include earlier readings. Missing evidence never proves compliance.
**Turning a module off clears its current stored observations**, including missing devices;
previous run summaries are retained. Downgrading the fleet migration removes all fleet observations.

**People → Equipment recovery** (admin only; GET `/api/v1/people/recovery`) groups outstanding
assets by inactive holder. It never returns equipment automatically. Absence from an upstream
snapshot alone does not make a person inactive.

### JumpCloud software review (optional, admin only)

Use **Integrations → Edit → Software review**. The three
options are disabled by default. **Software → JumpCloud review** opens the first enabled
report. Each view fetches fresh data using GET requests. Results are not written to the
database, and no employee usage or account endpoints are called.

| Setting | What the report shows |
|---|---|
| `software_inventory` | Observed macOS, Windows and Linux software plus managed application status. Supply `software_titles` as a list of 1–50 exact titles or macOS bundle IDs. The UI accepts one per line. Case and repeated spaces are ignored. |
| `saas_discovery` | Applications, approval status, discovery sources and matching JumpCloud owners. Approval is not a billing status. |
| `saas_finance` | Contract summaries, renewal windows and plan comparisons. Requires SaaS discovery. |

The inventory reads organization-wide lists and filters them in memory. A partial source is
marked; absence is not proof of uninstallation. A managed deployment is not a paid seat.
The per-report limit is `fleet_request_limit` (default 100, includes retries). The report requires access to the appropriate System Insights, software
management and/or SaaS read endpoints. A small limit may prevent large reports completing.

Annual contract costs, estimates and potential savings are separate totals by currency.
Contracts without a currency do not enter those totals. Summary IDs are contract IDs, not
application IDs. From **SaaS applications → Review plans**, monthly seat prices are shown
separately from the annual contract value. Unassigned seat estimates are not guaranteed savings.
Same-title local licenses are candidates only. Open their linked invoice records to verify
amounts manually; no PDFs are parsed, no records are automatically linked, and no prices change.

Admin API: GET `/api/v1/integrations/{id}/software?section=installed` (also `applications` or
`contracts`), or GET `/api/v1/integrations/{id}/software/applications/{application_id}` for plans.
Settings updates replace the whole settings object. Do not send masked values back as credentials.

## API authentication

Log in to get a session cookie, or use a static API token (create one under Admin → API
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

## MCP connector

The app can serve its own [MCP](https://modelcontextprotocol.io) endpoint, so Claude (and any
other MCP client) can search the inventory, look people up, create and update assets, hand
them out and take them back, read dashboard stats, and work through lost/stolen reports.
There is nothing to install on the client side: it is one URL on the deployment itself.

For public access, point public DNS (including IPv4) at an HTTPS endpoint on port 443.
Configure TLS and a reverse proxy to route `/mcp`, `/.well-known/`, `/oauth/`, and
browser sign-in paths to the app. Preserve the public `Host` and `Authorization` request
headers and the `WWW-Authenticate` response header. Trust forwarded headers only from
known proxy IPs; set `FORWARDED_ALLOW_IPS` accordingly. Do not expose HTTP credentials.

Set both variables on the Compose **app service** (a `.env` value alone is not passed
through unless referenced by the service):

```yaml
environment:
  MCP_ENABLED: "true"
  BASE_URL: https://assets.example.com
  # ALLOWED_HOSTS: assets.example.com  # if restricting hosts
  # FORWARDED_ALLOW_IPS: <trusted-proxy-ip>
```

Use the public HTTPS origin, without a path or trailing slash. If `ALLOWED_HOSTS` is set,
it must include the public hostname. Recreate the container during a maintenance window
(`restart` alone does not apply changed Compose environment settings):

```sh
docker compose up -d --force-recreate app
docker compose exec -T app printenv MCP_ENABLED BASE_URL
```

The canonical connector URL is **`https://assets.example.com/mcp`** (streamable HTTP).
Configuration alone does not establish public reachability.

Authentication is the app's own, in two flavours — a request with neither is refused:

- **Sign in (OAuth).** The app is its own authorization server, so there is no external
  identity provider to set up. A client that hits `/mcp` without credentials is pointed at
  the deployment's sign-in page, and after you approve the connector it holds a token tied
  to *your* account: it acts as you, with your role, and its changes are audited under your
  name. Clients register automatically using OAuth dynamic client registration and PKCE;
  no client secret is issued. OAuth access and refresh tokens are bearer credentials, not
  client secrets. Access defaults to read; write requires explicit approval by an admin.
- **An API token.** Create one under **Admin → API tokens** (shown once) and send it as
  `Authorization: Bearer <api-token>`. The token's role is the permission model: an
  **admin** token unlocks the write tools, a **viewer** token gives a read-only connector
  where write tools return a permission error. Lost/stolen reports are admin-only even
  for reads. Direct REST bearer access requires a static API token, not an MCP OAuth token
  (browser sessions also work).

**Claude.ai / Claude Desktop** — add a *custom connector* with the URL
`https://assets.example.com/mcp` and **sign in when prompted**. Choose OAuth with automatic
registration (DCR) when asked. Sign in to your own deployment, verify the callback host
and approve the access needed. OAuth preserves individual attribution. Where static
bearer authentication is offered, sharing an API token also shares its permissions.

**Claude Code** — either works:

```sh
# OAuth: add it, then run /mcp inside Claude Code and pick "authenticate"
claude mcp add --transport http assets https://assets.example.com/mcp

# or a static API token, with no browser step
claude mcp add --transport http assets https://assets.example.com/mcp \
  --header "Authorization: Bearer your-api-token"
```

**Upgrade to 1.3.8:** existing OAuth users must reconnect once because credential digests,
including refresh-token digests, are bound to the canonical MCP resource. Changing the public
origin also requires reconnecting. Static API tokens are unaffected.

Connected apps are listed under **Admin → API tokens → Connected apps** — one row per app
and user, with a **Revoke** button that disconnects it immediately (the app then has to be
reconnected and approved again).

### Check from outside the private network

Without credentials or redirect following, compare the responses to this verified baseline
(the enabled column uses `https://assets.example.com`):

| Request | Default settings | MCP enabled, public HTTPS BASE_URL |
|---|---|---|
| POST `/mcp` (JSON-RPC initialize) | 404 HTML | 401 with Bearer `resource_metadata` URL |
| GET `/mcp` | 404 HTML | 405, no event stream |
| POST `/mcp/` | 404 HTML | 307 to `/mcp` |
| GET `/.well-known/oauth-protected-resource/mcp` | 404 HTML | 200 JSON |
| GET `/.well-known/oauth-protected-resource` | 404 HTML | 200 JSON |
| GET `/.well-known/oauth-authorization-server` | 404 HTML | 200 JSON |

```sh
origin=https://assets.example.com
curl -sS -i "$origin/mcp" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"setup-check","version":"1"}}}'
curl -sS -i "$origin/.well-known/oauth-protected-resource/mcp"
curl -sS -i "$origin/.well-known/oauth-authorization-server"
```

Compare status, content type, challenge and advertised origins. Redirects, HTML challenges,
TLS errors or mismatched origins point to routing or configuration problems. Do not share
credentials, authorization codes or full logs. A matching baseline is not proof of a
successful Claude connection.

Notes:

- Serve it over HTTPS — tokens travel in a request header.
- `BASE_URL` must be the deployment's real public URL: OAuth discovery, the redirect back
  to the client, and the sign-in link are all built from it.
- If `ALLOWED_HOSTS` is set, it must contain the host the connector URL uses.
- The endpoint is stateless, so it works unchanged with several `WEB_WORKERS` behind a proxy.
- Start a session with `check_connection` (reports the role you are connected with) and
  `list_categories_and_lookups` (resolves category/location/vendor/company ids).

## Releases

Releases are published as [GitHub releases](https://github.com/armtch-dev/asset-manager/releases)
and multi-arch (`linux/amd64`, `linux/arm64`) images on GHCR:

```sh
docker pull ghcr.io/armtch-dev/asset-manager:latest
# or pin a version:
docker pull ghcr.io/armtch-dev/asset-manager:1.3.8
```

## Backups (SQLite)

Everything lives on the `/data` volume: the SQLite database (`/data/app.db`) and uploaded
files (`/data/files`).

```sh
# Online backup (no downtime):
sqlite3 /data/app.db ".backup backup.db"
```

Back up `/data/files` too — attachments are on disk, not in the database. For Postgres, use
standard `pg_dump` tooling.

## License

[AGPL-3.0](LICENSE). Modifications must remain open source under the same license, including
when the software is run as a network service rather than distributed.
