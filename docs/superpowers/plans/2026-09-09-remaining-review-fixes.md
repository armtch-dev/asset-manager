# Remaining review fixes

The user requested all medium/low findings. The original ranked report is absent
from the retained conversation and repository; its exact list has been requested.
The following remaining findings are confirmed in the code and retained context:

- Key renewal reminders by license, renewal date, and threshold; keep dedupe state
  independent of delivery-log retention and claim before asynchronous dispatch.
- Clean up staged attachment/thumbnail/logo files on failures before and during DB
  commit, preserving the original failure if cleanup also fails.
- Adopt only manual, unlinked people/assets during connector sync; preserve other
  provider ownership and deleted asset records.
- Load only current assignments on asset lists and CSV exports while preserving
  complete detail/history relationships.
- Remove silent truncation of assignment choices and avoid loading choices for viewers.
- Redirect expired HTMX sessions at page level instead of inserting login into a partial.

No new runtime dependencies. Preserve the existing uncommitted review and warranty
work. Validate with focused regressions, full pytest, Ruff, and migration checks.

## Results

All six confirmed items implemented. Full suite: 834 passed, seven pre-existing
duplicate OpenAPI operation-ID warnings. Ruff and diff whitespace checks pass.
SQLite migration tests cover upgrade, retained-delivery backfill, dedupe surviving
delivery deletion, and downgrade. No dependencies added. Existing installations
must run `alembic upgrade head` to create the renewal reminder ledger.

Limits: PostgreSQL and visual browser validation remain unavailable in this session.
Webhook delivery still uses the existing in-process executor: a process crash after
claiming a reminder but before delivery can lose it; guaranteed delivery needs a
durable outbox. File cleanup logs storage failures and preserves the original error;
it cannot guarantee object deletion while storage is unavailable. Coverage against
the original complete medium/low list remains pending receipt of that list.
