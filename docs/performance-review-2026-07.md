# Performance & Code-Reduction Review — July 2026

Read-only review of the full `app/` tree, templates, alembic schema, Dockerfile, and dev SQLite DB.
Scale assumptions: 5–50 users, ~5k assets, ~10–20k assignment rows, unbounded `audit_log` growth.

> **Concurrency caveat:** other agents were editing `app/services/assets.py`, `app/web/assets.py`,
> asset list templates, and `app/integrations/jumpcloud.py` *during this review*. `app/services/assets.py`
> was refactored mid-review (a `_assets_query(db, filters)` builder now exists at line 28, and
> `app/services/export.py:30` gained a `filters` param that briefly mismatched `app/api/export.py:39`
> before converging). Line numbers in those four files may drift; findings there are marked **[racing]**.

---

## 1. Query-layer findings

### 1.1 Missing indexes (the single biggest lever)

Verified against the live dev DB (`data/app.db`): the **only** non-unique index in the schema is
`ix_attachment_entity` (`alembic/versions/6a06c1f8bbd8_initial_schema.py:51`). Everything below is
served by full table scans. SQLite does not auto-index FK columns.

| Missing index | Query paths (evidence) | Impact at 5k assets | Risk |
|---|---|---|---|
| `assignment(asset_id, returned_at)` | `_open_assignment` — `app/services/assets.py:207` (hit on every assign/return, asset detail); `selectinload(Asset.assignments)` `IN (…)` on every list render — `app/services/assets.py:24`; export — `app/services/export.py:39` | Full scan of 10–20k rows per lookup; list render does 1 scan, every assign/return does 2+ | None (additive migration) |
| `assignment(person_id, returned_at)` | `_assigned_counts` — `app/web/people.py:62-67`; person detail current/past — `app/web/people.py:126-134`; `list_assets(assigned_to=…)` join — `app/services/assets.py` `_assets_query` **[racing]** | 1 scan per people-list render + 2 per person detail | None |
| `audit_log(entity_type, entity_id)` | `asset_history` — `app/services/assets.py:268`; `list_audit` — `app/services/audit.py:57` | **Worst grower.** `audit_log` gains a row per mutation *and per sync run forever*; at 100k rows every asset-detail page full-scans it | None |
| `asset(deleted_at)`, `asset(status)`, `asset(category_id)` | every list/filter/count — `app/services/assets.py:104` and `_assets_query`; dashboard counts — `app/services/stats.py:17-25` | Minor today (5k-row scans are ~1–2 ms) but each list render runs the scan twice (count + page). Cheap insurance | None |
| `sync_run(integration_id)` | `list_runs` — `app/services/integrations.py:147-150` | Scan grows one row per sync per integration (~1.4k rows/year at 6h interval × 1 integration) | None |
| `webhook_delivery(webhook_id)`, `webhook_delivery(event)` | prune query — `app/services/webhooks.py:314-321`; renewal dedupe — `app/services/webhooks.py:411` | Table is capped at 200/webhook, so bounded. Lowest priority of the set | None |
| `person(lower(email))` — or store email lowercased | sync fallback — `app/services/sync.py:169`; import dupe check — `app/services/imports.py:176` | See §2.1 — this one is O(n·m) inside sync | Expression index needs SQLite 3.9+/PG; both fine |

**Fix:** one alembic migration with `op.create_index` for the first five rows. ~20 lines, no code changes.
Note `Asset.__table_args__` already gives indexed `(source, external_id)` and unique `asset_tag`/`serial_number`
(`app/models/assets.py:23-27`) — upsert-by-external-id and tag-existence checks are already fine.

### 1.2 Real N+1: person detail past assignments

`app/web/people.py:127-134` loads up to 50 `Assignment` rows with **no eager load**, then
`templates/person_detail.html:97-98` reads `a.asset.asset_tag` / `a.asset.name` per row → up to 50 lazy
SELECTs per person-detail view. Fix: add `.options(selectinload(Assignment.asset))` to the query. One line, no risk.

### 1.3 No N+1 on the big list pages (confirmed — do not "fix")

- Assets list: `_LOAD_OPTIONS` (`app/services/assets.py:19-25`) eager-loads category/vendor/location/company/assignments→person; `templates/partials/assets_table.html:24-29` only touches those. Clean. **[racing]**
- People list: `selectinload(Person.location)` (`app/services/people.py:11`); assigned counts done as one GROUP BY (`app/web/people.py:62`). Clean.
- Licenses list: company/provider eager-loaded (`app/services/licenses.py:13`). Clean.
- API `from_model` mappers (`app/schemas/assets.py:92-102`, `people.py:53-57`, `licenses.py:66-71`) only read relations the service already eager-loaded. Clean.

### 1.4 Single-row write paths re-fetch + lazy-load (minor)

`create_asset`/`assign_asset`/`return_asset` call `get_asset` again after commit
(`app/services/assets.py`, e.g. the `asset = get_asset(db, asset.id)` after `db.commit()`). Because the
object is already in the identity map, `db.get(..., options=_LOAD_OPTIONS)` at `app/services/assets.py:116`
returns it **without applying the eager-load options**, so the subsequent `AssetRead.from_model` for the
webhook payload fires 4–5 lazy loads. ~5 extra queries per mutation — harmless at this scale; noted so
nobody assumes the options are doing anything on the re-fetch path.

### 1.5 `emit()` opens a session per mutation even with zero webhooks

`app/services/webhooks.py:366-371` — every asset create/assign/return and person create opens a fresh
session and scans `webhook` even when the table is empty. One tiny query per write; fine, but a
`if no enabled webhooks: return` fast path is a one-liner if write latency ever matters.

### 1.6 Assign modal loads 1000 people

`_active_people` — `app/web/assets.py:255` (`list_people(db, per_page=1000)`) then filters in Python and
renders every option (`partials/assign_modal.html`). Works to ~1000 people; push the `is_active` filter
into `list_people` and it's also one less footgun. Low priority. **[racing]**

---

## 2. Sync engine

### 2.1 O(n·m): person email fallback scans the person table per synced user

`app/services/sync.py:169`: `select(Person).where(func.lower(Person.email) == ext.email.lower())` runs for
**every** upstream user that doesn't match by `(source, external_id)` — and `lower(email)` cannot use the
unique email index. First sync of 2k users against 2k people ≈ 4M row visits. Steady-state it only hits
users not yet linked, but any tenant with service accounts (skipped, no email → fine) or unlinked users pays
it every run. **Fix:** build `{email.lower(): person}` and `{(source, external_id): person}` dicts once at
run start (one full-table read each) and do all person upserts against the maps. Also fixes the per-user
`(source, external_id)` SELECT at `app/services/sync.py:164-166`.

### 2.2 Per-device SELECTs are indexed but still 2–4 round trips/device

`_upsert_asset` (`app/services/sync.py:205-262`): per device — 1 SELECT by `(source, external_id)`
(indexed), optional serial fallback (indexed), `db.get(Category)` in `_maybe_correct_category:304`
(identity-map cached after first call — effectively free), `_get_or_create_category:321` SELECT by name
(unique-indexed). For in-process SQLite this is cheap (~2k devices → ~5k fast queries). For the optional
Postgres deployment the round trips dominate: preloading an asset map (as in 2.1) makes sync O(rows) with
~3 queries total. Worth doing together with 2.1; keep the flush-per-create for `next_asset_tag` correctness
(`app/services/sync.py:221`, `app/services/imports.py:288`).

### 2.3 Write transaction held open across network I/O (SQLite writer stall)

`_execute` (`app/services/sync.py:93-110`) starts flushing people (write lock taken at first flush,
`sync.py:185`) while `connector.fetch_devices()` is still **lazily paginating HTTP** —
`JumpCloudConnector.fetch_devices` (`app/integrations/jumpcloud.py:308-319`) yields per page mid-loop
**[racing]**, and Intune likewise (`app/integrations/intune.py:106-115`). Under WAL, readers are fine but
any web mutation (assign, edit, audit write) blocks until the sync commits — potentially minutes on a slow
tenant, surfacing as "database is locked" after the busy timeout. **Fix:** materialize
`users = list(connector.fetch_users(...))` and `devices = list(connector.fetch_devices(...))` before the
first upsert. Memory cost ~1–2 KB/device — trivial (the JumpCloud insights maps at
`jumpcloud.py:231-294` already hold the whole fleet in memory anyway).

### 2.4 Insights sweep memory profile — fine

`_fetch_insights` (`app/integrations/jumpcloud.py:231-294`) builds four whole-fleet dicts; dedupe sets are
bounded; `MAX_MACS=8` caps MAC lists. At 5k devices this is a few MB. `ComputerDetail.raw` stores the full
provider payload per device (`app/services/sync.py:281`) — DB bloat by design, not a runtime problem.

### 2.5 `_reconcile_missing` full-provider scan — fine

`app/services/sync.py:334` iterates all assets of the provider once per run with an in-memory `seen` set.
O(n), correct.

### 2.6 A killed run stays "running" forever

Not perf, but adjacent: `SyncRun.status` defaults to `running` (`app/models/ops.py:35`); if the process dies
mid-run nothing ever finalizes it, and `Integration.last_sync_at` stays stale so the scheduler will happily
start another run next tick (fine) while the zombie row confuses the UI (`templates/partials/run_row.html`
polls it forever if it polls on `running`).

---

## 3. Web/HTMX layer

- **Row vs table swaps:** list pages swap the whole `#assets-table` div (`templates/assets_list.html:24`,
  `partials/assets_table.html:2`), 25 rows/page — right-sized, not a problem. Search is debounced 300 ms.
  Detail-page actions use `HX-Redirect` (full reload) — acceptable for admin actions.
- **Partial sizes:** the biggest partial is `admin_tab_webhooks` because `_tab_context` loads 20 deliveries
  × full JSON payloads per webhook (`app/web/admin.py:74-84`) — one query per webhook (N+1 by design, few
  webhooks; fine).
- **Static asset caching:** `StaticFiles` mount (`app/main.py:63-67`) sends ETag/Last-Modified but **no
  Cache-Control**, so every page load revalidates `app.css` (34 KB), `htmx.min.js` (48 KB),
  `alpine.min.js` (45 KB) and two 350–390 KB Inter woff2 fonts (`static/fonts/`). All 304s, but 5 extra
  request round trips per navigation. Cheap fix: wrap the mount with a middleware adding
  `Cache-Control: public, max-age=86400` (fonts/JS effectively never change between image builds).
- **Thumbnails:** `FileResponse` per request (`app/api/attachments.py:72-80`) with a DB auth lookup — fine
  at this scale; FileResponse emits ETag/Last-Modified so browsers get 304s. No Cache-Control here either;
  same middleware covers it if desired. Not worth pre-signing or nginx offload at 50 users.
- **Session verification cost:** confirmed cheap — `resolve_session` (`app/services/auth.py:75-83`) is an
  itsdangerous HMAC check + `db.get(User)` (PK lookup). **argon2 runs only at login / password change**
  (`app/web/auth.py:55`, `app/services/auth.py:99`). No per-request hashing.
- **Per-request DB write for API tokens:** `resolve_api_token` commits `last_used_at` on **every** bearer
  request (`app/services/auth.py:293-294`). Each automated API call is a WAL write; under a chatty n8n flow
  this is the most frequent writer in the system and contends with sync commits. Fix: only update when
  stale (e.g. `> 60s`), 3 lines.
- **Scheduler tick cost:** one SELECT over `integration` per minute (`app/scheduler.py:35`) — negligible.
  Note the tick thread runs due syncs **sequentially** (`scheduler.py:48-49`), so two due integrations run
  back-to-back; acceptable, but a slow JumpCloud tenant delays the Intune sync.
- **Login page:** the icon macro re-parses the 40-entry `ICON_PATHS` dict per render
  (`templates/partials/_macros.html:3-44`) — Jinja compiles this once per template; negligible.

---

## 4. Code-reduction opportunities

Honest accounting; "worth it" means collapse without behavior change and low review burden.

| # | Duplication | Evidence | Est. LOC saved | Worth it? |
|---|---|---|---|---|
| 4.1 | `_mask_value` copied verbatim | `app/services/integrations.py:31-35` ≡ `app/services/webhooks.py:147-151` | 8 | **Yes** — move to a shared util |
| 4.2 | `app_version()` copied verbatim | `app/main.py:46-48` ≡ `app/web/__init__.py:28-30` | 6 | **Yes** |
| 4.3 | Unique-name check ×6 | `lookups.py:37-42`, `integrations.py:23-28`, `webhooks.py:169-174`, `people.py:48-53`, `auth.py:274-275`, `assets.py:_check_unique` | ~35 | **Yes** — `ensure_unique(db, column, value, exclude_id, message)`; messages stay per-caller |
| 4.4 | Service update pattern (dump → before/after → setattr loop → `build_diff` → conditional `write_audit` → commit → re-get) | `assets.py:update_asset`, `people.py:69-81`, `licenses.py:80-99`, `lookups.py:55-66`, `webhooks.py:218-246`, `integrations.py:89-111` | ~70 | **Partly** — extract the before/setattr/diff/audit core (~10 lines each ×6). The secret/settings special-casing in webhooks/integrations should stay hand-written |
| 4.5 | Web form-CRUD triplets (`_form_page` + create/edit POST with identical `try/except HTTPException → re-render`) | `app/web/assets.py:82-168`, `people.py:70-170`, `licenses.py:60-162` | ~100 with a generic helper | **No / defer** — the three differ in checkboxes, select options, redirect targets; a factory would be harder to read than the duplication. A small `except HTTPException → errors dict` helper (~15 saved) is the worthwhile subset |
| 4.6 | Admin `_*_response` helpers ×4 same shape | `app/web/admin.py:145-152, 211-221, 367-377, 501-509` | ~30 | **Marginal** — same file, easy to collapse to `_tab_response(tab, **ctx)`; low risk |
| 4.7 | Attachment upload/delete route pairs (asset vs license) | `app/web/assets.py:280-320` ≡ `app/web/licenses.py:171-212` (template + ownership check differ) | ~35 | **Marginal** — parameterize entity_type/template; fine either way |
| 4.8 | `from_model` boilerplate vs `model_validate` | `app/schemas/assets.py:91-102`, `people.py:53-57`, `licenses.py:66-71`, `webhooks/integrations to_read` | ~30 with computed fields | **No** — the explicit mappers are 5–10 lines each, obvious, and avoid lazy-load surprises from `@computed_field` on ORM objects. Keep |
| 4.9 | Two auth dep paths (API bearer+cookie vs web cookie+redirect) | `app/api/deps.py:20-38` vs `app/web/deps.py:16-33` | ~15 | **No** — deliberately different failure modes (problem+json 401 vs redirect). Merging couples them for no gain |
| 4.10 | Lookups API router factory | `app/api/lookups.py:25-58` | — | Already done well; the pattern to copy, not a finding |
| 4.11 | Test helper duplication | `tests/helpers.py` is already the shared layer; a handful of tests re-post inline payloads | ~20 | **No** — test clarity beats DRY here |
| 4.12 | `_webhook_form` / integrations `values={k: str(v)…}` form-flatten | `app/web/admin.py:399-404`, `app/web/integrations.py:88,123` | ~10 | **Marginal** |

**Total identified: ~360 LOC. Realistic "worth the churn" subset (4.1–4.4, 4.6): ~150–170 LOC**, all
mechanical, no behavior change. The web-layer factoring (4.5) is where an over-eager cleanup would hurt.

---

## 5. Container / runtime

- **Image:** clean 3-stage build (`Dockerfile`); tailwind toolchain and pip cache never reach the final
  layer; `COPY app/` after the venv layer preserves dependency caching. Only nit: `npm ci || npm install`
  (`Dockerfile:8`) silently degrades to non-reproducible installs when the lockfile drifts.
- **Workers vs SQLite:** entrypoint defaults `--workers 1` (`docker/entrypoint.sh`) — correct. **But
  `WEB_WORKERS>1` is offered in docker-compose comments with no guard:** each uvicorn worker runs the full
  lifespan, so N workers ⇒ N APSchedulers (`app/main.py:41`) ⇒ the 1-minute tick races
  `check_due_integrations` in every worker; two workers can both see an integration as due and both
  `create_run` (`app/scheduler.py:43`) → duplicate concurrent syncs into one SQLite file. Either document
  "WEB_WORKERS>1 requires Postgres + external scheduler" or gate `start_scheduler()` on a lock/env flag.
- **APScheduler in-process:** right call at this scale (no extra container, no broker). Trade-offs to note:
  jobs die with the process (see zombie `running` runs, §2.6) and a long sync inside the tick thread delays
  the daily license-renewal job only if they collide at 07:00 (`app/scheduler.py:68-76`) — acceptable.
- **Startup:** `alembic upgrade head` on every boot + `seed_defaults` (two cheap SELECTs, `app/seed.py:18,23`)
  + dev-only `create_all` check. Startup is I/O-trivial; no findings.
- **SQLite pragmas:** WAL + foreign_keys on connect (`app/db.py:12-16`). Consider adding
  `PRAGMA busy_timeout=5000` and `PRAGMA synchronous=NORMAL` explicitly — with WAL, `synchronous=NORMAL` is
  the standard pairing and cuts fsyncs per commit; busy_timeout makes writer collisions (§2.3) wait instead
  of erroring. Two lines in `_sqlite_pragmas`.
- `pool_pre_ping=True` on SQLite (`app/db.py:20`) is a harmless no-op-ish ping; leave it.

---

## 6. Top 10 ranked actions (impact × effort)

| # | Action | Impact | Effort | Why | Safe to automate? |
|---|---|---|---|---|---|
| 1 | Alembic migration adding indexes: `assignment(asset_id,returned_at)`, `assignment(person_id,returned_at)`, `audit_log(entity_type,entity_id)`, `asset(deleted_at)`, `asset(status)`, `asset(category_id)`, `sync_run(integration_id)` | High (audit_log is unbounded) | Low | Every hot path in §1.1; purely additive | **Yes** — additive DDL, zero code changes |
| 2 | Sync: preload person maps (email-lower, external-id) per run | High on first/large syncs | Low-Med | Kills the O(n·m) scan at `sync.py:169` | **Yes with tests** — `tests/test_sync.py` covers link-by-email |
| 3 | Sync: materialize connector results before first flush | High during syncs (unblocks web writers) | Low | §2.3 lock-across-network-I/O | **Mostly** — behavior-neutral, but touches `sync.py` **[racing]** — coordinate |
| 4 | `PRAGMA busy_timeout=5000` (+ `synchronous=NORMAL`) in `app/db.py:_sqlite_pragmas` | Med | Trivial | Converts writer collisions into short waits | **Yes** |
| 5 | Eager-load `Assignment.asset` in `app/web/people.py:127` | Med (50-query N+1 → 2) | Trivial | §1.2, the one real N+1 | **Yes** |
| 6 | Throttle `ApiToken.last_used_at` writes (update only if >60 s stale) | Med under automation load | Trivial | §3, per-request WAL write | **Yes** — one test asserts last_used_at updates; adjust |
| 7 | Guard/document scheduler when `WEB_WORKERS>1` | Med (prevents duplicate syncs) | Low | §5 workers race | **Yes** (env-flag gate) |
| 8 | Cache-Control middleware for `/static` | Low-Med (5 revalidations/nav, 740 KB fonts) | Low | §3 static caching | **Yes** |
| 9 | Dedup 4.1–4.3 + 4.6 (~80 LOC mechanical) | Code health | Low | Verbatim copies, single-file helpers | **Yes** |
| 10 | Sync: preload asset external-id map (Postgres-relevant) + `emit()` zero-webhook fast path | Low on SQLite | Med | §2.2, §1.5 | **Partly** — asset map touches racing file; do after edits settle |

---

## 7. Non-goals confirmed (things that look scary but aren't — leave them alone)

- **`count()` subquery on every list render** (`assets.py:104`, `people.py:31`, `licenses.py:41`,
  `audit.py:58`): two 5k-row scans per page view ≈ 1–2 ms in-process. Not worth caching or estimating.
- **Leading-wildcard `ilike` search** (`_assets_query` q-branch, `people.py:26`): unindexable by design;
  5k-row scans are fine. FTS5 would be over-engineering at this scale.
- **`FileResponse` per thumbnail/download** (`app/api/attachments.py:59-80`): ETag 304s make repeat views
  cheap; no need for nginx/X-Accel or pre-signed URLs.
- **Argon2 at login** (`app/services/auth.py:31`): ~50–100 ms once per session, by design. Verified it is
  *not* on the per-request path.
- **The double `get_asset()` after commit** (`app/services/assets.py`, §1.4): identity map makes the
  re-fetch free; the lazy loads it triggers are 4–5 PK lookups per mutation. Ignore.
- **`Asset.open_assignment` Python-side scan** (`app/models/assets.py:59-61`): iterates an already-loaded
  list; correct given assignments are eager-loaded everywhere it's used.
- **Per-request Session creation** (`app/db.py:47-52`): sessions are cheap; pooling is already handled by
  the engine.
- **1-minute scheduler tick / daily renewal check** (`app/scheduler.py`): one indexed-scale SELECT per
  minute; the renewal dedupe scan (`webhooks.py:408-416`) reads ≤200 rows per webhook.
- **Inline SVG icon macro & Jinja globals** (`_macros.html`, `app/web/__init__.py:74-93`): compiled once
  per template by Jinja's cache.
- **JumpCloud insights maps in memory** (`jumpcloud.py:231-294`): a few MB for the whole fleet; do not
  stream-ify. **[racing]**
- **`_recent_runs` / admin webhook deliveries N+1** (`app/web/integrations.py:25-33` eager-loads;
  `admin.py:78-84` is one query per webhook with ≤ a handful of webhooks): fine.
- **Postgres-vs-SQLite dual support**: `pool_pre_ping`, tz-naive round-trip shims (`sync.py:357-364`,
  `scheduler.py:37-38`) look redundant but each guards a real dialect difference. Keep.

---

## Security notes (in passing — not an audit)

- **Session cookie lacks `secure=True`** (`app/services/auth.py:61-68`, also preauth at `:253-260`).
  Behind the assumed TLS proxy this should be conditional on `base_url.startswith("https")` or a setting.
- **No CSRF tokens on web POSTs** — mitigated by `samesite=lax` on the session cookie; state-changing GETs
  don't exist. Acceptable for an internal tool, worth a comment somewhere.
- **No login rate limiting** (`app/web/auth.py:47`, `app/api/auth.py:27`): argon2 slows brute force but
  nothing stops it; TOTP preauth *does* cap attempts (`PREAUTH_MAX_ATTEMPTS`, `auth.py:103`).
- **Webhook URL validation is lexical only** (`app/services/webhooks.py:89-102`, documented): a public
  hostname resolving to a private IP still gets POSTed (SSRF-ish). Admin-only feature; documented trade-off.
- **`docker-compose.yml` ships a literal placeholder SECRET_KEY** — the app enforces *presence* in prod
  (`app/config.py:38-39`) but can't detect the placeholder; consider rejecting the known string.
- **Fernet key = SHA-256(SECRET_KEY)** (`app/integrations/base.py:146-148`): rotating SECRET_KEY silently
  bricks all stored integration/webhook/TOTP secrets — worth a README warning more than a code change.
- API tokens hashed with plain SHA-256 (`auth.py:267`) — fine for 256-bit random tokens; not passwords.
