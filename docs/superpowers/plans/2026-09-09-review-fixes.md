# Review fixes

Approved scope: assignment integrity, lifecycle validation, login 2FA attempt limits,
and core input validation; then blocking calls, preserved filters, and dashboard links.

1. Add one-open-assignment database constraint, shared assignment/lifecycle guards,
   and a migration that reports ambiguous historical ownership without modifying it.
2. Store and atomically enforce the three-attempt, five-minute login verification
   window server-side, shared by web and API; invalidate consumed challenges.
3. Constrain core create/update inputs and validate referenced records, retaining
   existing API representations and installed dependencies.
4. Run the existing suite plus regressions before proceeding to web improvements.
5. Move synchronous service work out of async request handlers using FastAPI's
   existing worker pool; retain asynchronous request parsing.
6. Reuse list context after bulk actions, retain filters/page size in URLs, and
   link dashboard warnings to lists using matching date/status/deletion predicates.
7. Run tests, lint, isolated migration upgrade/downgrade, and local app smoke checks.
   Browser checks depend on a connected browser; preserve existing warranty edits.

## Verification

Completed all seven areas. Full suite: 808 passed, seven existing duplicate OpenAPI
operation-ID warnings. Ruff passes for app, tests, and the two new migrations;
`git diff --check` passes. SQLite upgrade/downgrade and duplicate-history recovery
pass. Local login and dashboard/list HTTP smoke checks pass on isolated demo data.
Concurrency regressions cover assignment/delete races, double assignment, stale
asset/person state, and parallel 2FA attempts. PostgreSQL runtime verification was
unavailable because Docker was not running; visual browser checks remain unavailable
because no browser is connected. Existing warranty work was preserved.

Existing installations must run `alembic upgrade head` before starting this version.
Ambiguous open assignments must be corrected before the new index can be installed.
