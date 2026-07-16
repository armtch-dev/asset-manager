# UX review — July 2026

**Method.** Hands-on walkthrough in Chrome against the live app at `127.0.0.1:8901` (real data, ~92 assets), on 2026-07-16, as three personas: an IT admin doing daily work (assign / return / edit / import), a read-only viewer, and a first-run evaluator. Areas covered: login + 2FA, dashboard, assets list (search, filters, pagination, bulk bar), asset detail (History / Attachments / Notes tabs, assign modal), asset form, people list + person detail, software, integrations + sync logs, all five admin tabs, account page, dark mode (dashboard / assets / detail), plus CSS-level checks for focus styles, color tokens, and responsive rules.

**Caveats.** The app was redeployed mid-review (v0.3.1 → v0.3.2) and a JumpCloud sync re-assigned ~36 assets while I was testing, so some observations describe both the "all unassigned" and "mostly assigned" states of the same table. Browser automation intermittently froze the tab, so admin tab panels and the import modal were reviewed from their server-rendered HTML rather than pixels, and true narrow-viewport rendering (< 1024 px) is **untested** — responsive behavior below is inferred from the CSS (`w-16` sidebar rail below `lg`, `overflow-x: auto` table wrappers). Software area has zero records, so its populated states are untested. Bulk delete and bulk apply were inspected but not executed against the live data.

## Verdict

The bones are good: a restrained zinc-plus-blue shell, consistent card and table components, correct pill semantics for sync status, honest microcopy on the account page, and a login → 2FA flow that gets the details right (error banner preserves email, code field is auto-focused). But the app currently fails its own core promise in small, compounding ways: the one thing an admin does most — get from a 92-row table into an asset — is gated behind a 60 px mono link while the bold name is dead; filters race each other and lie about the result; nothing in the UI ever says "working…"; keyboard focus is invisible on every button and link; and the brand ramp visibly changes hue between the login screen and the buttons. None of these are expensive to fix, but together they put the product noticeably below the Supabase/Twingate bar it's aiming for. Fix the Critical and High items and the same UI will read a full grade higher.

---

## Critical

### C1. Keyboard focus is invisible across the app
- **Where:** every `<button>` and `<a>` (checked `.btn-primary` computed style: `outline: none`, `box-shadow: none` when focused; `app.css` contains **zero** `:focus-visible` rules and exactly one `focus:ring-*` utility, on inputs only).
- **What's wrong:** tabbing through the assets table, bulk bar, pagination chevrons, or header actions gives no visual indication of where you are. Text inputs are the only elements with a visible focus ring.
- **Why it matters:** keyboard-first admins (and anyone tabbing through the dense filter bar) are flying blind; it's a WCAG 2.4.7 failure.
- **Fix:** add a global `:focus-visible { outline: 2px solid var(--brand-600); outline-offset: 2px; }` (light) / `outline-color: var(--brand-400)` (dark) rule, and delete nothing else — this is one CSS block.

### C2. Filter changes race each other; the table silently shows wrong results
- **Where:** assets list filter bar (`/assets`), each `<select>` fires its own `hx-get` on change.
- **What's wrong:** changing two filters in quick succession (Status → Category, ~1 s apart) produced a table filtered by only the *first* filter while both selects displayed values — the second response lost the race and the stale swap won. Reproduced; spacing the changes ~2 s apart gives correct combined results (65 in-stock laptops).
- **Why it matters:** the daily "find all in-stock laptops" task produces a wrong list with no signal that anything failed. Wrong-but-plausible data is worse than an error.
- **Fix:** put the filters in one form with `hx-sync="this:replace"` (abort the in-flight request when a new one starts). One attribute.

### C3. No request feedback anywhere (no HTMX indicators)
- **Where:** every HTMX interaction — search, filters, assign modal open, admin tab switches, bulk apply.
- **What's wrong:** there is no `hx-indicator`, spinner, skeleton, or disabled state during any swap. When a fragment loads slowly (or a request dies), the UI is indistinguishable from "nothing happened", so users double-click. During the review the assign-modal request sat pending with zero feedback — the button doesn't even depress into a loading state.
- **Why it matters:** trust. Admins on VPN/slow links will click Assign twice and file bug reports for actions that were merely in flight.
- **Fix:** add a shared `hx-indicator` pattern: 300 ms-delayed spinner in the table toolbar for list swaps, and a disabled+spinner state on the triggering button (`htmx-request` class is already emitted by htmx; style `.htmx-request .spinner`).

---

## High

### H1. In the assets table, the visual click target is dead — only the tag is a link
- **Where:** `/assets` rows: the bold asset **name** (the largest, most clickable-looking element) is plain text; the only link is the small mono `IT-0090` tag. Clicking the name does nothing. People rows, by contrast, are clickable across the row — the two main tables behave differently.
- **Why it matters:** at 92 rows this is a repeated miss for every navigation, and the inconsistency with People means users never build a reliable habit.
- **Fix:** make the name a link to the same href, and add a row-level click target (whole `<tr>` navigates, checkbox/quick actions excepted) in *both* tables.

### H2. Bulk bar appears with "0 selected" and wraps into a cramped two-line pile
- **Where:** assets list floating bulk bar.
- **What's wrong:** (a) changing a *filter* select summoned the bulk bar showing "0 selected" with an armed-looking Delete button — it should only appear when ≥ 1 row is checked; (b) at ~1370 px the bar wraps: Status/Category/Location/Apply on line one, Delete + dismiss orphaned on line two, with the destructive action landing directly under a select; (c) there is no **Assign to person** bulk action — the most common batch task for an IT admin (new-starter hardware) — while bulk *category* (rarely batched) made the cut.
- **Fix:** gate visibility on `selected.length > 0`; give the bar a fixed single-row layout with the Delete separated by a divider and right-aligned; add "Assign…" as the first bulk action.

### H3. Filter/search state never reaches the URL
- **Where:** assets list. `?q=` and `?status=` are honored server-side on load, but UI-driven filter changes leave the URL at `/assets`.
- **What's wrong:** a filtered view can't be bookmarked, shared with a colleague, or recovered after Back/refresh. (Also: the natural guess `?category=1` silently no-ops — the real param is `category_id`; a wrong param should not fail silent.)
- **Fix:** add `hx-push-url="true"` to the filter form so the querystring mirrors state; alias `category` → `category_id` or 400 on unknown filter params.

### H4. Dead filters and dash-desert columns waste the table's horizontal budget
- **Where:** assets list. "All locations" and "All companies" selects render with **zero options** (none configured); ASSIGNEE and LOCATION columns were `—` for every row pre-sync and LOCATION still is; UPDATED shows a uniform "22m ago" for all 92 rows because sync touches everything.
- **What's wrong:** meanwhile **Model** — the field admins actually scan for ("who has the M1 Airs?") — has no column, and search matches hidden fields (model/serial) so result rows look unrelated to the query ("macbook" returns "Jennifer.KD4X2HF0H6" with nothing visible containing "macbook").
- **Fix:** hide (or disable-with-hint "No locations yet — add in Admin → Lookups") filters whose option set is empty; add a Model column; either drop UPDATED or make it "last human edit"; when a search matches a hidden field, echo the matched value as a muted second line under the name.

### H5. The brand ramp changes hue mid-scale — the app has two identities
- **Where:** everywhere brand color is used. Measured from `app.css`: `brand-50 #EAFDFC` / `brand-100 #BFEAF5` / `brand-300 #91D8E4` are **cyan** (~180–190°) while `brand-400 #82AAE3` / `brand-600 #4172B8` / `brand-700 #315A96` are **steel blue** (~215°). The login/2FA screens (brand-50 wash) read minty-teal; every button and active nav item reads muted indigo. The "current" assignment chip mixes both in one component (`border-brand-300` cyan on `text/bg` blue).
- **Why it matters:** this is the visible seam of the retheme — first-run evaluators see a teal product at login that turns blue after auth. It reads as unfinished, not as a palette.
- **Fix:** rebuild the ramp as one perceptual family (e.g., OKLCH interpolation from a single hue, or a deliberate monotonic cyan→blue drift with brand-300/400 bridging at ~200°), then re-check the login wash, primary buttons, focus rings, and "current" chip against both modes.

### H6. Error surfaces speak developer, not operator
- **Where:** integrations sync log; audit trail; asset audit tab.
- **What's wrong:** a failed sync renders the raw client exception — `error: Client error '406 Not Acceptable' for url 'https://console.jumpcloud.com/api/v2/applemdms/…/devices?…'` — with no plain-language cause or next step. Audit entries render internal field names ("`assigned_to, status`") and internal IDs ("Asset #90", "integration #1") instead of asset tags and integration names. The dashboard activity feed compounds it: fifteen consecutive rows of "Assign — sync · asset #90 / #88 / #87…".
- **Why it matters:** viewers and junior admins can't act on "406 Not Acceptable"; and "#90" forces a mental join the app already knows how to do.
- **Fix:** map known API failures to human copy ("JumpCloud rejected the Apple MDM request (406). Check the API key's MDM scope — View technical details") with the raw string collapsed underneath; render entity references as linked labels ("IT-0090 · Anthony"); collapse N same-typed sync events into one row ("Sync assigned 36 assets").

---

## Polish

### P1. Dashboard stat cards
Six cards, one broken rhythm: "WARRANTY / EOL ≤ 60D" wraps to two lines so its number sits ~14 px lower than its five siblings. Cards are also inert — TOTAL ASSETS / IN STOCK / ASSIGNED beg to deep-link to the corresponding filtered `/assets` view (which needs H3 to be linkable). Shorten to "WARRANTY ≤ 60D" (or set a fixed label height) and wrap each card in the filter link.

### P2. Category chart card
The "Assets by category" card is fixed-height with four thin bars floating in a mostly empty container; all bars are the same brand periwinkle. Let the card hug content, and consider labeling counts as "66 laptops" on hover or linking each bar to the filtered list (same destination as P1).

### P3. Pagination footer is split and undersized
Rows-per-page sits in its own row above the "Showing 1–25 of 92 · 1 / 4 · ‹ ›" row (two stacked footers), and the chevrons are ~24 px icon-only targets with no page-number affordance. Merge into one footer row (count left, per-page + pager right) and give chevrons a 36 px hit area. Column headers also scroll away — make `thead` sticky under the topbar; it's a one-class change with the existing scroll container.

### P4. Empty states don't invite action
"No software found." + a "1 / 1" pager and an Export button for zero rows (software); "Never assigned." / "No audit entries." in dashed boxes (asset detail); "No API tokens." (admin). The Notes tab gets it right ("No notes. Add one.") and webhooks gets it best (explains what webhooks do, then "Add one to notify n8n…"). Standardize on that pattern: one sentence of what belongs here + inline action ("Add your first software"); suppress pager/export chrome when the set is empty.

### P5. Native `confirm()` for destructive actions
Bulk delete, Return, and Retire use browser `confirm()` with "(s)" pluralization ("Delete 3 selected asset(s)? This cannot be undone."). Functional and honest — but visually foreign to the product and unstylable. Replace with the existing modal component: real count, the affected asset tags (first 5 + "and 12 more"), destructive button styled `btn-danger`.

### P6. Form-level inconsistencies
- Select placeholders: "Choose a category…" (asset form, good) vs bare "—" for Condition/Vendor/Location/Company — "—" is a value, not an instruction.
- Primary action alignment: right-aligned on the asset form (Cancel / Create asset), left-aligned on the account page (Save changes). Pick one (right, matching the asset form).
- Validation relies on native browser bubbles (`required` attrs) while login renders a styled error banner — the two error voices don't match; adopt the banner + red field outline for server-side errors and keep native for required-empty.
- Both form pages are single narrow left-aligned columns leaving a third of the content area blank at 1633 px; either center the column or use the space for contextual help.

### P7. Microcopy grab-bag
- "Interval — every 360 min" → "every 6 hours" (integrations card).
- Integration name renders lowercase "jumpcloud" beside the properly-cased "JumpCloud" provider label.
- Lookups tab column "Computer type — Yes/No" is jargon for "counts as a computer?"; rename to something honest like "Computer (syncs from MDM)".
- People sort is ASCII-case-sensitive: "it admin" sorts after "Yashesh Shah". Sort case-insensitively.
- Person detail "Since Jul 16, 2026" — that's the import date shown as if it were tenure; label it "Added" (or hide until it means something).
- Activity verbs: feed badge says "Sync" but row text repeats "sync · integration #1" — drop the duplicate word.

### P8. Non-semantic green
"In Stock" (emerald) is a reasonable semantic, but the People table gives *every* row two green pills ("Full Time" contract + "Active" status), so green stops meaning anything. Contract type is a category, not a success state — render it as a neutral zinc pill and keep green for genuinely positive states (Active, Success, In Stock).

### P9. Static assets re-download on every navigation
`app.css`, `htmx.min.js`, `alpine.min.js`, and `InterVariable.woff2` return 200 (full body) on every page load — no `Cache-Control`/`ETag`. Every navigation pays the full font+CSS+JS cost; on a remote deployment this will make the app feel slower than it is. Add hashed filenames + `Cache-Control: immutable`, or at minimum ETags.

### P10. Search input's only label is its placeholder
"Search tag, serial, name, hostname…" disappears the moment you type. Acceptable-ish for a search box, but add an `aria-label="Search assets"` and consider surfacing the search scope in a tooltip; also the ellipsized placeholders in the bulk bar ("Status…") aren't labels at all — those selects need `aria-label`s.

---

## Quick wins (≤ 1 h each)

1. Global `:focus-visible` outline rule (C1).
2. `hx-sync="this:replace"` on the filter form (C2).
3. Show bulk bar only when `selected.length > 0` (H2a).
4. Make asset name a link (H1, first half).
5. Sticky `thead` on list tables (P3).
6. Hide/disable empty Location & Company filters with a hint (H4a).
7. "every 360 min" → humanized interval; "jumpcloud" → display name (P7).
8. Shorten "WARRANTY / EOL ≤ 60D" label so the stat row baseline aligns (P1).
9. Neutral pill for contract type (P8).
10. Case-insensitive people sort; assign-modal person list too (P7).
11. Merge the two pagination footer rows (P3).
12. `aria-label`s on the search input and bulk-bar selects (P10).
13. Cache headers on `/static/*` (P9).

## Worth designing properly

1. **Row-level actions & navigation model for tables** — clickable rows, hover quick-actions (Assign / Edit), and a consistent contract shared by assets and people tables (H1).
2. **Bulk operations bar v2** — selection-gated, single-row layout, "Assign to person" as the lead action, styled confirm modal for delete (H2/P5).
3. **URL-as-state for lists** — pushState for search/filters/page, so views are shareable and Back works; then make dashboard stat cards deep-link into those views (H3/P1).
4. **One brand ramp** — rebuild brand-50…700 as a single perceptual hue family, re-audit both modes for the seams (login wash, buttons, chips, focus ring) (H5).
5. **Human-readable event system** — one rendering layer for audit trail, activity feed, and sync logs: linked entity labels, verb normalization, batch collapsing, and an error-copy map with collapsible technical detail (H6).
6. **Assign-flow depth** — typeahead person picker (the native select already holds ~35 options and will not scale), assignment date/note, and an "Assign" quick action available from the list row, not only the detail header.

## What the app does well — don't regress these

- **Login/2FA flow details:** failed login keeps the email, clears the password, and explains itself in a proper banner; the 2FA field is auto-focused with a "000 000" hint and a "Back to sign in" escape hatch.
- **Account page microcopy:** "Ask an administrator to change your email address", the 2FA "Enabled since…" pill, and the frank session-lifetime note are exactly the right voice.
- **Import modal contract:** "the whole file is imported only when every row is valid" + a downloadable template — clear, atomic, trustworthy.
- **Webhooks tab explainer:** states what it does, retry policy, and signature header up front; the best empty state in the product.
- **Accessibility seeds:** per-row checkbox labels ("Select IT-0090"), an aria-labeled dark-mode toggle, and semantic `<details>` for sync logs.
- **Dark mode overall:** genuinely coherent — zinc-950 surfaces, readable pills, no white flashes; the theme toggle persists across pages.
- **Export honors filters:** the CSV export reflects the active search/filter set (verified: full 92, 55 with `status=in_stock`, 31 with `q=macbook`) — a feature many mature tools get wrong. (Drop the misleading `per_page` param from the link, though.)
- **Asset form structure:** Identity / Purchase / Lifecycle grouping with example placeholders ("MacBook Pro 14\"", "A2918") and the auto-generated-tag hint is genuinely good form design.
- **Status pill semantics** (Success/Error on sync history, Assigned/In Stock/Retired on assets) are consistent and correctly colored — extend, don't replace.
