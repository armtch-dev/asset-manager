# JumpCloud sync: subagent execution plan

**Status: A, B and D1–D3 implemented locally, plus Phase C hardware, Apple, security and recovery. Tenant-dependent work, usage privacy approval and release pending.** All milestones remain on the 1.3.x line. Baseline: v1.3.0, commit `cf07f99`. The [technical review](../../jumpcloud-sync-review.md) is the evidence and field dictionary. Numbers in the **Review** column refer to its 55 recommendations. Versions are proposed milestones, not release instructions.

**First deliverable:** prove the six highest-risk failures with synthetic data, then make the existing sync safe. The first new inventory feature is a read-only comparison between managed systems and JumpCloud Assets. Do not turn on a new source just because its API exists.

## How to run the plan

1. The lead reads `AGENTS.md`, `PLAN.md` in full and the linked review. Verify the current branch, existing changes, Alembic head (baseline `6d0f3a8c1e42`) and test baseline. Ensure both planning documents are available to workers; untracked files do not follow a fresh worktree. Pass the relevant review rows directly if necessary.
2. Start only the tasks whose **Needs** are complete. Give each worker the common brief below, its row and its acceptance checks. Use one fresh implementation subagent per task, separate worktrees for parallel edits, and an independent reviewer per milestone. Keep at most three implementation tasks active. The lead owns integration, resolves disagreements and runs the merged tests.
3. Each worker starts with a failing test or a characterization test. Return changed files, before/after evidence, test commands and results, assumptions and remaining risks. Do not mark a task complete from a summary alone. The lead checks the diff and reruns the reproducer. Mark the checkbox only after acceptance.
4. Keep one writer for shared code. The lead integrates changes to `app/services/sync.py`, connector registration, route registration, scheduler wiring, shared templates and docs when multiple tasks contribute. One migration owner maintains a single Alembic chain. Other workers deliver isolated helpers, fixtures and tests, not competing revisions. No parallel edits to the same path in a shared checkout.
5. Stop at each milestone for the independent review and release gate. An unavailable tenant capability blocks that module, not the core safety patch. Never skip required tests or label an unverified capability ready.

### Common worker brief

> Implement only task **[ID]**, using the listed review rows and approved decisions. Read the repository instructions and full build plan before code. Inspect callers, schema, exports, permissions and tests. Keep business logic in services and routes thin. Preserve Intune, existing API contracts, manual overrides, tombstones, audit history and read-only JumpCloud behavior. Use fixtures or HTTP mocks; no credentials, production data or live requests. No dependency changes, commits to main, releases or external writes. If the change needs another owner's file or an unverified API assumption, stop and return the exact dependency. Provide test evidence, including one negative case.

### Decisions before enabling a live source

| Decision | Safe default if unanswered | Needed by |
|---|---|---|
| Which organization and region owns existing links? Are there several JumpCloud configurations? | Quarantine ambiguous links and block unsafe writes. Never assign records to the first integration. | Existing deployment rollout, B1 |
| Who may authorize custody? | Keep local handover authoritative. Suggest graph matches. Require explicit opt-in for verified primary-user auto-assignment. Do not silently change an existing customer's policy. | A3, B4 |
| Who owns costs, dates, lifecycle, locations and categories? | Preserve local data; present proposals only. Never replace a QR tag. | B4 |
| Which modules and data retention periods are approved? | New sources off. No raw diagnostic expansion, individual usage tracking or external mutations. | B2 onward |
| What is normal inventory variation? | Block suspicious drops and require admin review until a threshold and confirmation policy are approved. | A3 |

**Evidence packet:** request anonymized, structurally faithful v1 systems/users pages including totals and primary-user variants; v2 field configurations, select options, linked/unlinked asset examples, and optional MDM/Search/SaaS responses only for approved modules. Compare against the review's spec fingerprint. Never add the Downloads file, production responses or API keys to the repository.

## A — v1.3.1: protect existing inventory

**Dispatch:** A0 first. Then A1 and A2 in parallel. A3 follows both. A4 and A5 can overlap after A3; A6 measures the integrated result. If the patch must be small, release A0–A3 plus the redaction checks first; finish the remainder before B.

| Task / worker | Needs | Review | Deliverable and acceptance test |
|---|---|---|---|
| [x] A0 Regression lead | Baseline | 1–6 | In new focused test files reproduce account cross-marking, truncated lists, lost/repair reassignment, sparse refresh erasure, stale-user assignment and a first-device 404. Define which failures block inventory writes. Hand failing tests to owners, not a failing main branch. |
| [x] A1 Integration guard | A0 | 1, 10 | In integration services, schemas and entry points guard create, edit, manual and scheduled runs against unverified organization changes and multiple ambiguous feeds. Check existing configurations, not only new ones. Allowlisted region and org settings only; don't enable unverified v1 routes. Verify credential rotation doesn't change account identity. |
| [x] A2 Connector engineer | A0 | 2, 4, 6, 11 | In `app/integrations/base.py` and `jumpcloud.py` return run-local coverage, binding provenance and warnings. Validate envelopes, totals, IDs, duplicates and forward progress. Isolate 404 from systemic denial. Bound retries, timeouts and rate-limit waits. Test concurrent calls, a partial binding page and a failed second device page. No shared mutable warning control flow. |
| [x] A3 Reconciliation engineer | A1, A2 | 1–6 | Own `app/services/sync.py` for this task. Verify feed scope again immediately before writes. Require complete core snapshots, suppress suspicious mass absence and retain last-good optional data. Require current-run active person, approved evidence and eligible in-stock device. Test detach, manual return, concurrent handover, deleted device, partial disk totals, denied→restored enrichment and a repeated identical run. |
| [x] A4 Identity engineer | A3 | 7–9 | Safely backfill serials and handle email changes by stable ID. Reject placeholders and collisions; update lookup maps. Preserve explicit categories and refined models. Test recycled email, re-enrollment, manual adoption, conflicting UUID and an existing Intune link. Do not merge records automatically. |
| [x] A5 Operations engineer | A3 | 12, 13 | Deliver sanitized run summaries and viewer-safe diagnostics in integration API, run rows and webhooks. Use existing status values plus explicit quality. Verify secrets, email and raw responses are absent from viewer output; rollback reports zero applied writes. Preserve warranty extraction before narrowing stored payloads. Coordinate persistent fields with migration owner. |
| [x] A6 Performance engineer | A4, A5 | 14 | Measure requests, SQL count, peak memory and runtime on identical synthetic small and large fleets before/after. Fold enrichment pages into bounded maps, load open assignments only, cache categories. Confirm unchanged outcomes and no network reads inside the inventory write phase. |

**Contract to freeze at A0:** run identity, organization and resource scope; full versus targeted mode; per-module complete/partial/unavailable result; observed timestamp and source; proposed changes versus committed counts. Distinguish missing, null, false and zero. Define how the old Intune connector remains supported. Only a complete, same-scope full run may reconcile missing records. The caller must never infer completeness from an empty warning list.

## B — v1.3.2: read-only Assets pilot

**Dispatch:** B1, B2 and B3 can start independently after A passes. B4 is the integration point. B5 must demonstrate the read-only pilot before B6 can change local records.

| Task / worker | Needs | Review | Deliverable and acceptance test |
|---|---|---|---|
| [x] B1 Migration owner | A, account mapping | 1, 55 | Add typed source links, scoped by integration, verified organization, resource kind and upstream ID. Preserve legacy fields and existing serial/email uniqueness. Backfill only provable matches. Test two organizations with identical external IDs, two source IDs for one device, integration removal, upgrade and rollback. Keep A1 guard until all lookup and missing paths use scoped links. |
| [x] B2 Register adapter | A, Assets fixtures | 15–18 | Discover configurations/options by scope and ID, project current labels, parse typed values, paginate device lists and use targeted summaries only for exceptions. Test absent `jcSystemId`, duplicated labels, changed options, false/zero/null and a denied module. No v1 replacement. |
| [x] B3 Controls engineer | A | 48, 49 | Add capability tests and module settings, visible through API and UI. Report empty, inaccessible, unsupported and incomplete separately. Distinguish contact, collection, last seen and last successful sync. Verify a working systems endpoint cannot falsely certify another module. |
| [x] B4 Evidence engineer | B1–B3 | 19–22, 25, 30 | Join systems to asset records, normalize locations and accessories, reuse existing hardware fields, compare ownership, price/currency, warranty and deployment. Reuse warranty proposal logic. Test register-only stock, system-only devices, duplicate serials, parent cycles, untyped references and mismatched owners. No local business-field changes during preview. |
| [x] B5 Review workflow engineer | B4 | 23, 24, 50, 51 | Implement read-only exceptions, drill-down counts, targeted refresh, export and on-demand remote timeline through common services. Verify UI/API parity, role boundaries, no remote history replay, no inventory changes from preview, and zero unrelated missing flags after single-device refresh. |
| [x] B6 Approval engineer | B5, explicit policy approval | 24, 52, 55 | Add admin-only accept, ignore-until-changed, pin, link and unlink. Recheck versions/identity on submit; reject stale decisions. Audit old/new values and reasons, notify after commit. Replaying a decision must not duplicate inventory or custody. Enable a second account only after a reviewer demonstrates isolation through sync, API, UI and exports. |

**Migration constraint:** the existing unique `(source, external_id)` keys cannot represent overlapping IDs across accounts. Document and test the legacy read strategy before B1 merges. Do not blindly dual-write conflicting IDs, drop uniqueness to make a test pass, or cascade-delete a local record. Ambiguous backfill is a review queue. A rollback to provider-only reconciliation is unsafe once multiple scopes exist; disable affected syncs first.

## C — v1.3.3: optional fleet modules

After B, run C1–C3 independently. Then dispatch C4–C6 as their evidence becomes available. Each worker owns its provider-specific parser, sanitized fixtures, mapping and tests. Route shared changes through the lead. An unavailable module stays off; its failure must not block other modules.

| Task / worker | Needs | Review | Deliverable and acceptance test |
|---|---|---|---|
| [x] C1 Hardware | B | 26–29 | Chassis/VM evidence, physical vs usable disk, battery retention and OS build/patch facts. Test duplicate APFS volumes, removable media, zero capacity, unknown chassis and unsupported readings. No fabricated end-of-support dates. |
| [x] C2 Apple | B | 33–35 | Separate serial, UDID and MDM ID matches. Show enrollment, supervision, capacity and certificate/token expiry. Test conflicting enrollments and unknown units. Leave ABM disabled without a validated schema and approved permissions. |
| [ ] C3 Android | B, EMM samples | 36 | Enterprise → device list → budgeted detail lookup. Test ID encoding, storage units, incomplete page, BYOD exclusion and duplicate systems. No automatic creation of unmatched devices. |
| [ ] C4 Fleet experience | C1, available C2/C3 results | 31, 32, 37, 41 | Add optional encryption, health and policy summaries and expose mobile facts in detail/API/CSV. Distinguish unknown, stale, unsupported and failed. Validate mobile layouts and sensitive-field exclusions. No recovery keys or raw policy output. |
| [ ] C5 Recovery and peripherals | B, approved group scope | 38–40 | Suggestions for recurring USB devices, group/site mappings and employee recovery. Test temporary USB removal, indirect groups, inactive users, excluded scope and returned equipment. No inferred ownership or automatic returns. |
| [ ] C6 Scheduling and Search | A6, B, module timings | 53, 54 | Add opt-in cadences and request ceilings. Measure Search against direct reads using a caller-visible schema. Compare IDs, directness, coverage, duplicates and costs. Keep existing reads if parity fails. Retain periodic complete snapshots. |

## D — v1.3.4: software and financial review

Start after the shared controls and retention policy are approved. Independent of any unavailable mobile module. D1 and D2 may overlap. D3 and D4 need the verified application mapping but must not share files. Keep employee usage off unless separately authorized.

| Task / worker | Needs | Review | Deliverable and acceptance test |
|---|---|---|---|
| [x] D1 Software inventory | B, C6 budget | 42, 43 | Pilot an allowlist of macOS apps, Windows programs and Linux packages. Compare observed installs with deployment status. Test version aliases and partial inventories; never count packages as paid seats. |
| [x] D2 SaaS discovery | B, SaaS permission | 44 | Resolve application, catalog and owner IDs; handle missing names and discovery sources. Verify an unapproved app does not become an inactive contract. |
| [x] D3 Finance | D2, billing fixtures | 45, 46 | Reconcile contracts, license plans, seats, renewals, currency, actual and potential spend against local invoices. Test contract vs application IDs, monthly vs annual amounts, unlimited/free terms, multi-plan totals and incomplete detail. No automatic price changes. |
| [ ] D4 Usage review | D2, privacy approval | 47 | Verify account joins and bounded usage windows. Default to aggregates; distinguish absent telemetry from inactivity. No automatic revocation or reclamation. If not approved, record as deferred rather than bypassing the gate. |

## Independent verification and handoff

For **each** milestone, give a different reviewer this brief: “Inspect the merged diff against the review IDs. Try to reproduce a cross-account match, a partial read treated as complete, a manual override being lost, a viewer seeing restricted data and a repeated run creating duplicates. Report actual evidence, severity, file and test. Do not edit.” The lead sends failures back to the owner, reruns the failed case and reviews the resulting diff.

- [ ] Recheck upstream responses with synthetic fixtures. Include authentication failure, access denied, malformed data, missing IDs, repeated pages, throttling and server timeout. Assert no unapproved provider writes.
- [ ] Run focused tests first, then all tests from the merged checkout. Use a disposable PostgreSQL database, never a production URL. If unavailable, explicitly mark the release gate blocked.

~~~sh
.venv/bin/pytest -q tests/test_sync.py tests/test_integrations_api.py tests/test_perf_hardening.py
.venv/bin/ruff check app tests
.venv/bin/pytest -q
TEST_DATABASE_URL="${DISPOSABLE_POSTGRES_URL:?set a dedicated test database}" .venv/bin/pytest -q
node --test tests/*.test.cjs
npm --prefix tailwind run build
git diff --check
~~~

- [ ] For schema changes, verify one migration head, old populated DB → head, fresh DB → head, rollback and re-upgrade on both engines. Run the application and check health, manual and scheduled sync, restart recovery and unchanged Intune behavior. Use separate disposable databases for migration checks.
- [ ] For UI changes, follow the project's frontend skills. Check admin and viewer flows in both themes and narrow widths, keyboard access, HTMX failures, export scope and dashboard count/list agreement.
- [ ] Before live rollout, obtain explicit permission for a read-only pilot in one approved organization. Compare two consecutive complete previews against source records, check request counts and verify that the second run creates no duplicates. Record discrepancies without storing raw data.
- [ ] If isolation, completeness or custody fails, stop affected syncs. Disable the new module, preserve evidence and inventory, and reconcile any committed changes from the audit trail with approval. Never roll back by blindly replaying upstream records.
- [ ] Return a milestone report: review IDs, diff, actual test results, migration recovery evidence, unavailable checks and remaining decisions. Do not bump VERSION, push, tag or publish without a separate release request.

## Phase A implementation notes

A0 reproduced eight failures. A1 allows one feed, rejects ambiguous org changes, and supports admin verification before key reset. US routing only. A2/A3 validate snapshot completeness, protect custody and stop a run if at least half of previously present systems disappear. A4 handles email changes and serial backfills with conflict checks. A5 adds nullable summaries (Alembic head `7c93f2a41b08`), admin-only logs and reduced raw retention. A6 caches categories and folds Insights pages into per-source maps, discarding incomplete aggregates.

### Local measurements, not production forecasts

Compared the first safety batch to the integrated code using in-memory SQLite, synthetic HTTP pages of 100, zero directory users, one primary reference per system, eight network interfaces per device (40 for the stress case). SQL statements counted via SQLAlchemy events, memory via Python tracemalloc; elapsed times are individual runs including tracing, not service targets. The stress fixture used 512 characters of extra metadata per interface instead of 256.

| Fleet and run | Reads before → after (HTTP) | SQL before → after | Peak MiB before → after | Seconds before → after |
|---|---|---|---|---|
| 50 create | 11 → 11 | 364 → 314 | 1.21 → 1.18 | 0.15 → 0.15 |
| 50 repeat | 11 → 11 | 16 → 16 | 0.67 → 0.71 | 0.03 → 0.04 |
| 500 create | 51 → 51 | 3,514 → 3,014 | 4.12 → 4.47 | 1.25 → 1.24 |
| 500 repeat | 51 → 51 | 16 → 16 | 4.75 → 4.91 | 0.18 → 0.22 |
| 500 create / 20,000 interfaces | 211 → 211 | 3,514 → 3,014 | 17.79 → 4.90 | 1.96 → 1.78 |
| 500 repeat / 20,000 interfaces | 211 → 211 | 16 → 16 | 17.79 → 5.01 | 0.67 → 0.64 |

All repeats produced zero creations and zero updates. The benefit is bounded high-volume enrichment memory and one less query per new asset, not a general speedup. Identity tracking costs some memory on typical fleets. Independent review found three additional issues: deleting one of two legacy feeds, contradictory serial evidence, and partially malformed disk totals. Regression checks cover each.

## Phase B implementation notes

- B1: additive source-link migration `ab314fc09d52`. No organization ownership was inferred or backfilled. The legacy single-feed guard remains mandatory.
- B2–B3: GET-only adapter, validated paging, field and option discovery, opt-in preview and access checks for the three register lists. A live tenant must confirm permissions, actual configurations and supported field labels. No custom mapping editor or cached option dictionary.
- B4–B5: read-only comparison, evidence and exceptions, all-rows export, targeted summary and remote history. Legacy identities are provisional and never adopted by preview. Cross-scope links and contradictory evidence are excluded or flagged. No tenant data was used for testing.
- Independent review: corrected a locations-only lookup failure, cross-scope legacy fallback and conflicting links suppressing local-only records. Added regression coverage.

- B6: approved policy implemented behind a second, default-off setting. Local link/unlink and accessory import, per-field decisions, persistent pins, stale review checks, audit and post-commit notifications. Migration head `f0e94b7d210c`. No JumpCloud writes or automatic custody changes in approval mode. Independent review led to mixed-scope blocking, locking candidates before validation and preserving pins when mappings change.

## Phase C implementation notes

- C1/C2: optional hardware, battery, OS and storage summaries; conservative Apple enrollment joins and expiring configuration dates. No Apple Business Manager calls. Migration head `a14590ed8f21` adds nullable observations. No dependencies added.
- C4 partial: mobile system tab and per-device JSON/CSV, admin-only encryption and selected security facts. No TPM, device policy or alert joins without verified formats and source identities.
- C5 partial: inactive-holder queue is available to admins. No USB discovery, group/site rules or absent-user inference without an approved scope.
- C6 partial: configurable extra Insights interval and request budget, shared mount and disk reads, partial retry and rotated starting source. Search is not a replacement for direct reads without schema and parity evidence.
- Review fixes: module opt-out also clears previously missing devices, base and optional Apple capacity use the same unit check, and a partial budget no longer postpones all later sources for the full cadence.

**Next gate:** obtain redacted Google EMM samples (enterprise list, device list and detail), BYOD policy, allowed group IDs and Search schema before proceeding with C3 or tenant-dependent parts of C4–C6. Compare two authorized register previews before enabling approvals on a live feed. No production access or release performed.

## Phase D implementation notes

- D1–D3 are admin-only, opt-in and on demand. Application discovery, installation evidence and financial summaries are separate. No periodic collection, upstream mutation, account history or persistent software snapshots. The configured title list is encrypted with integration settings.
- Renewal counts use nonoverlapping windows. Contract summaries and per-application plans retain separate identifiers. The annual comparison uses active monthly/yearly local amounts only in the same currency. Invoice links support human verification; invoices are not parsed or automatically linked.
- Independent review found bundle/title collisions, missing catalog-name fallback for plan detail and inconsistent currency formatting. Regression tests exercise each fix.
- D4 is deferred: no employee account or usage reads without separate privacy and retention approval. Validate actual read access and sample reports against the tenant before production rollout.
