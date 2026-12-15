# Asset Manager UI/UX review

**Baseline:** `442b412968494053f7334a52e113e9ed0db12baa` (v1.2.10). I built Tailwind and ran the app from a separate `git archive` of HEAD. All line numbers refer to that commit, not the concurrent working-tree edits. The README screenshots predate the current workspace and were not used as evidence of its appearance.

**Keep the existing visual language. Fix what people can trust about an action before restyling it.** The desktop inventory makes it easy to distinguish two identically named laptops by tag. That distinction disappears in the default export. The most serious problems follow the same pattern: what the operator sees or just selected differs from what the app saves, downloads or displays next.

## Implementation status after review

The findings below describe the original build. The following changes address the reported defects; the separate design suggestions are not release criteria.

| Findings | Changes in the working tree |
|---|---|
| F1, F9 | Bulk fields reset when selection clears. Assignment includes email. Controls wrap, require input, keep errors by the action and report counts. |
| F2, F8 | New accounts and tokens default to Viewer. Admin tables can be scrolled by keyboard and touch. |
| F3, F4 | Exports read live filters at activation. Assets always include the tag. Saved preferences and the picker retain a linked identity. The full-export API is unchanged. |
| F5 | Clearing a billing operand clears the calculated amount. Explicit totals survive unrelated edits; the detail page identifies saved amounts that do not match the calculation. Existing data was not rewritten. |
| F6, F7 | Tabs synchronize requests and handle failures. Native dialogs contain focus, restore it on close and keep assignment drafts on validation errors. |
| F10, F11 | Filtered inventory explains matching dates. People URLs retain filters and paging, page controls focus results, and detail links restore matching same-origin list queries when the browser provides them. |
| F12–F15 | Detail headers identify the record first. Assigned assets cannot be retired from the page. Narrow views retain device context. Profile layout, labels, errors, upload controls and contrast were revised. |
| F16, F17 | Unconfigured AI import is not offered. Recoverable AI errors retain input. The public report confirms receipt, not delivery, and avoids inventing ownership. |

## What to fix first

| Order | Where | Why first | Done when |
|---|---|---|---|
| 1 | Assets, bulk actions (F1) | I changed a second device to Lost while trying to edit only its condition. On a phone the unwanted status and Apply can both be off-screen. | Clearing a selection clears its draft; every change is visible and reachable before submission. |
| 2 | Admin, Users and API tokens (F2) | Both create forms preselect Admin, even for a token whose example name is `ci-read-only`. | Untouched forms create viewers. Admin requires an explicit choice. |
| 3 | Assets, export and column picker (F3–F4) | A quick export downloaded 63 records instead of 21. A settled default export omitted the visible identifiers. | Downloaded rows match the current filters; records remain identifiable on screen and in CSV. |
| 4 | Software, edit cost (F5) | Clearing seats previewed `0.00` but left the old monthly total on the saved record. | Preview, saved detail, list and export agree for empty, zero and positive values. |
| 5 | Asset and Admin tabs, shared dialogs (F6–F7) | A delayed response put the wrong form under the selected tab. Keyboard focus moved behind a modal. | The latest tab owns its panel; keyboard users can complete, correct and dismiss a dialog without leaving it. |

## Evidence and scope

- **Browser** means reproduced in headless Chromium with Playwright, using a temporary SQLite database and synthetic data: 63 assets, repeated models, two people with the same name, an open assignment, lifecycle dates and software costs. I checked admin and viewer views, light and dark themes, desktop at 1366 × 820, phone at 390 × 844, and selected layouts at 768 and 1024 px wide and 720 × 320. Measurements describe those fixtures, not all installations.
- **Source** means the behavior follows from the named baseline files but I did not exercise that path end to end. **Suggestions** are design judgments to validate, not defects. Impact is the risk to a user, not a claim about production incidents. P1 means incorrect results, unintended changes or a major access barrier; P2 means avoidable friction or a misleading state with a workaround; P3 is polish.
- I checked keyboard paths, network requests, downloaded CSV headers and row counts, and sampled contrast and form names with axe-core. This is not a full accessibility certification. I did not test with a screen reader, real touch hardware, other browser engines, a physical label printer, live AI, directory sync or external notification delivery.
- **Review criteria:** Ponytail favors the smallest fix in the existing Jinja, HTMX, Alpine and Tailwind stack. Linear's design principles inform the emphasis on fast navigation, precise selection, keyboard access and quiet hierarchy. Frontend Design informs the focus on actual equipment, owners and dates. Unslop UI informs the copy and decoration pass. Modern Web Guidance informed the responsive table, form, focus and dialog checks.

## Preserve these strengths

- **Asset identity:** the name, monospace tag and text status badge work together. Hiding the separate Tag column puts the tag under the name instead of wasting another column. Preserve this on small screens (`templates/partials/assets_table.html:57–72`).
- **Real state, not decoration:** keep active navigation, labeled status colors, the current assignment marker, and the dashboard's linked counts. Status filters use native radios with visible focus. The existing compact-row preference is useful for high-volume work (`templates/base.html:51–58`, `templates/account.html:12–18`, `tailwind/input.css:117–131,153–155`).
- **Recovery that works:** a duplicate asset tag produced a specific error and retained my notes. An invalid CSV identified the row, field and unknown category and explicitly said nothing was imported. Reuse those patterns in other forms (`templates/asset_form.html:28–52`, `templates/partials/import_modal.html:17–49`, `app/web/imports.py:61–68`).

## P1 · Verified findings

### F1. Bulk edits carry old values into a different selection

**Browser · `/assets`, select any row.** Choose Status → Lost, clear the selection with ×, select a different in-stock device, choose Condition → Good and press Apply. The request included both `status=lost` and `condition=good`. The second device's detail confirmed **Lost** and **Good**. Clearing changes only the IDs. Alpine hides the controls without resetting them, and Apply submits every select.

The same bar has two more hazards:

- At 1366 px it is about 965 × 150 px, wraps onto three lines and leaves Delete alone on the last line. At 768 px its left edge is at −98 px. At 390 px Status ends at −110 px and Apply starts at 570 px. The five fixed-width selects cannot wrap within their group. This blocks touch access to bulk edits even though the table itself scrolls.
- Bulk Assign showed two indistinguishable “Alex Smith” options. The single-asset dialog shows email too. Guessing here can assign a whole batch to the wrong employee.

**Fix:** reset all pending values whenever the selection becomes empty, including when the last checkbox is unchecked. Keep the count, Clear, Assign and Edit visible in a bounded bar. Show just the chosen action's fields in a wrapping region or existing dialog outlet; submit only that group's intended changes. Show the intended fields in the action label or summary. Use the email already loaded for each person. Keep Delete separate and confirmed. Label the header checkbox “Select all on this page” because it selects `pageIds` only.

**Check:** repeat the sequence above by both clearing methods. Only condition should change. At 390 and 768 px, verify both edges of every control, the selection count and the last table row are reachable. Test two people with identical names.

**References:** `templates/partials/assets_table.html:107–121,164–258`, `templates/partials/assign_modal.html:21–26`, `app/web/assets.py:217–232,653–665`.

### F2. Untouched creation forms grant the highest role

**Browser + source · `/admin` and `/admin?tab=tokens`.** Both Role selects rendered `admin`. The option loop puts Admin first, with no explicit selection. The browser posts that value, so the route's `viewer` default for an omitted field does not protect the operator. The token name hint suggests the opposite permission. I verified the selected values and traced submission, not a production grant.

**Fix:** select Viewer explicitly in both forms, independent of option order. Give Role a connected label and a short explanation of write access when Admin is selected. Keep deliberate admin creation available. Verify the created role with untouched forms, after validation errors, and with an explicit Admin choice.

**References:** `app/constants.py:7`, `templates/partials/admin_tab_users.html:15–28`, `templates/partials/admin_tab_tokens.html:23–35`, `app/web/admin.py:285–306,638–659`.

### F3. Export can use the previous search and omit the visible asset tag

**Browser · `/assets` → Export CSV.** Type `ThinkPad` and immediately click Export CSV. During the 300 ms debounce the link still targets the unfiltered list. The file had 63 data rows; the settled result had 21. A user sending a subset to another team may send the entire inventory instead. This is a filter mismatch, not evidence of a permissions bypass.

With filters settled, the default download had `name,category,status,assignee,location`. It lacked `asset_tag` even though every name cell displayed one. Repeated models cannot reliably be reconciled. People already exports both name and email from its combined cell.

**Fix:** derive the download from the current validated filter values at activation, or mark export unavailable as soon as a filter changes, including the debounce interval, until the matching response succeeds. Do not silently re-enable a stale URL on failure. Include `asset_tag` exactly once when it is displayed under Name or in Tag. Preserve the separate full-export API contract. Say “Export filtered results” when scoped; row selection is not the export scope.

**Check:** compare IDs and headers before and after the debounce, after pagination and with Tag toggled. Repeat the quick-click check on People and Software, which also refresh links after a response (source risk, not separately reproduced there).

**References:** `templates/assets_list.html:42–58`, `templates/partials/assets_table.html:7–23,57–65`, `templates/partials/column_picker.html:46–57`, `app/services/export.py:35–41,56–81,144–173`, `templates/partials/people_table.html:10–13`, `templates/partials/licenses_table.html:1–5`.

### F4. Columns can remove every record link or expand an export unexpectedly

**Browser · `/assets` and `/people` → Columns.** Hide Name with Tag already off, or hide Name on People. The rows retain a pointer `onclick` but no visible detail link. This also reproduced as a viewer on Assets and persisted after reload. Hiding every column leaves blank rows. Export then omits `columns` entirely and returns the full default CSV, including fields such as notes, rather than the empty visible set.

**Fix:** keep at least one linked identity visible (Name or Tag for assets, Name for people). Enforce this when restoring saved preferences as well as on change. Never interpret an empty UI selection as a request for all fields. Keep Reset to defaults. Verify Tab → Enter opens a record after toggling, reloading and filtering, and check exports from an old all-hidden preference.

**References:** `templates/partials/column_picker.html:22–55,67–86`, `templates/partials/assets_table.html:57–65,132–145`, `templates/partials/people_table.html:34–37,70–76`, `app/services/export.py:14–23,144–173`.

### F5. Clearing a billing input leaves a stale per-user total

**Browser · Software → Edit.** Save a monthly per-user subscription at 17.20 × 4 seats. Clear Seats and save again. The preview showed `0.00`; the saved view showed Seats `—`, “17.20 / user × 0 seats” and **68.80 USD / month**. Finance cannot tell which amount to use. Ordinary changes from three to four seats calculated correctly.

**Fix:** distinguish missing from zero. For a calculated price, either require both inputs or show “Not calculated” and clear the derived total when one is missing. Use the same rule in the preview, service and detail. Avoid posting inactive per-user fields in per-license mode; `x-show` alone leaves them in the form. Preserve any intentional API support for explicit totals. Test clearing each operand, zero, switching models, reload and CSV.

**References:** `templates/license_form.html:15–21,77–107`, `app/web/forms.py:29–44`, `app/services/licenses.py:73–83,99–114`, `templates/license_detail.html:63–73`.

### F6. A slower tab can overwrite the selected panel

**Browser, simulated latency · `/assets/{id}` and `/admin`.** I delayed the Attachments GET by 700 ms, clicked Notes about 110 ms later and waited. Notes remained selected over the file uploader. Delaying API tokens then clicking Audit log left Audit log highlighted over the token creation form, with `?tab=tokens` in the URL. This can put a sensitive action in the wrong context.

**Fix:** synchronize the tab **GETs** on their common parent using the existing latest-request-wins pattern from Assets filters. Do not cancel unrelated writes. Commit selected state, panel identity and URL together on success; keep the previous state and report failure on error. Add arrow-key navigation and one tab stop per tablist, or use ordinary linked sections. Admin currently lacks selected-state and panel associations; Asset has partial semantics but ArrowRight stayed on History.

**Check:** reverse the response order, introduce a failed request, then use keyboard navigation and browser Back. Highlight, accessible selection, panel and URL where applicable must agree.

**References:** `templates/asset_detail.html:164–181`, `templates/admin.html:12–27`, `templates/assets_list.html:33–36`, `templates/base.html:24–29`.

### F7. Dialogs leave focus behind and can lose the handover note

**Browser · Asset → Reassign.** Focus stayed on Reassign; Tab reached Edit behind the backdrop. Selecting the current holder and submitting a note produced a valid 409 message but returned a blank note and person selector, with focus on the document body. At 720 × 320 the error dialog heading sat at y = −32 and its submit button extended below the viewport. AI import's button started at y = 348. Escape alone does not make these custom overlays keyboard accessible.

**Fix:** use one named native `<dialog>` opened with `showModal()` at the existing outlet, or provide equivalent modal focus containment, inert background, Escape and trigger restoration. Bound content height and allow internal scrolling as CSV import already does. On a failed swap preserve non-secret input, focus the error or invalid field, and exclude the current holder from eligible replacements. Do not refill password fields. Apply the focus pattern to import, integration and admin dialogs after the assignment flow works.

**Check:** complete and cancel by keyboard, including Shift+Tab, failed submission and retry. No background control should receive focus while open. At short heights both Close and the final action must be reachable.

**References:** `templates/base.html:164`, `templates/partials/assign_modal.html:4–36`, `app/web/assets.py:692–721`, `templates/partials/ai_import_modal.html:2–7,37–40`, `templates/partials/import_modal.html:2–7`.

### F8. Admin actions are clipped on narrow screens

**Browser · Admin → Users.** At 390 px the table was 748 px wide in a 292 px `overflow-hidden` card. The Deactivate button began at x = 728. Status was cut off and there was no user-scrollable horizontal wrapper. Unlike Assets, swiping the table is not a reliable way to reach those actions. **Source:** the token, connected-app and lookup tables use the same clipping pattern.

**Fix:** reuse the inner `overflow-x-auto` region from Audit log, keep the rounded card outside it, and give the scroll area a name and keyboard access. Keep the email or token name visible while reaching actions, or place actions below the identity on narrow screens. Test long addresses, a user with 2FA enabled and every action at 390 px and high zoom.

**References:** `templates/partials/admin_tab_users.html:31–50,60–89`, `templates/partials/admin_tab_tokens.html:38–39,103–104`, `templates/partials/admin_tab_lookups.html:34–35`, `templates/partials/admin_tab_audit.html:17–19`.

## P2 · Verified workflow and presentation issues

### F9. Bulk feedback can be out of view and out of date

**Browser · Assets, bottom of page one.** Select the last row and press Assign without a person. The error appeared 1,186 px above the viewport while the bar stayed visible. After a search removed the selection, the same error remained above the new results. My successful edit in F1 cleared the bar without a success message. A retry can look necessary even when the request completed.

**Fix:** disable incomplete actions, show failures next to the active controls, and clear obsolete messages when selection or results change. Return a count for update/delete as assignment already does. Announce success through a persistent polite status region and blocking errors through an alert. Preserve the selection on a correctable error.

**References:** `templates/assets_list.html:126–128`, `templates/partials/assets_table.html:2–6,192–202`, `app/web/assets.py:196–263`, `templates/partials/_macros.html:144–156`.

### F10. Dashboard drill-downs hide the dates that explain the result

**Browser · Dashboard → Needs attention → Warranty / EOL ≤ 90d.** The filter opens correctly, but the default columns are Name, Type, Status, Assignee and Location. Neither qualifying date is visible. Collapsing Filters leaves a plain “Filters” label and “All assets” selected. An operator must remember the hidden scope and inspect records to decide what to replace first. At 390 px the first result started at y = 859, below the initial viewport.

**Fix:** show a removable active summary such as “Warranty or end of life within 90 days” beside the result count. Surface the matching date and its kind in each row while this filter is active, without overwriting saved column choices. Give filtered zero results a Clear filters action. Verify warranty only, EOL only, both, and the Past EOL route. Keep dashboard and list predicates shared.

**References:** `templates/dashboard.html:26–42`, `templates/assets_list.html:29–38,61–63,114–123`, `templates/partials/assets_table.html:75–80,101–102,149–155`, `app/services/export.py:56–75`, `app/services/stats.py:26–32`.

### F11. Table navigation loses position or query context

**Browser · Assets and People.** Clicking Next at the bottom of 25 assets left focus on `body` and the new table body starting 1,083 px above the viewport. A reviewer can miss the first rows of page two. In People, searching “Alex” narrowed the rows and export, but the URL stayed `/people` and reload cleared the query. Assets and Software restored their searches on reload.

**Fix:** on explicit page changes only, bring the results heading or first row into view and move focus to a stable, named results target. Announce the range. Do not move focus on each keystroke. Reuse the canonical query response pattern for People, including page and contract type. Check Back, refresh and copied links against the visible rows and export.

**References:** `templates/partials/_macros.html:158–202`, `templates/people_list.html:26–47`, `app/web/people.py:36–65`, `app/web/assets.py:175–184`, `app/web/licenses.py:56–64`.

### F12. Asset detail puts actions before identity and offers a known-invalid action

**Browser · assigned asset.** The page's `h1` is “All assets”; the actual device name is an `h2`. On the 390 px view, Return, Reassign, Edit, QR label and Retire occupied three rows before the device. Current holder started at y = 1,040. Retire was the only red action. Confirming it returned “already has an open assignment. Return it first.” The edit form already respects that restriction.

**Fix:** make the device name the `h1`, keep All assets as navigation, and put tag, status and linked holder together before handover controls. Show Return and Reassign prominently when held. Omit Retire until eligible or explain “Return before retiring” in place. Include tag and holder in the return confirmation. Retain server checks for concurrent changes.

**References:** `templates/base.html:132–137`, `templates/asset_detail.html:6–49,115–124`, `templates/asset_form.html:55–61`, `app/services/assets.py:317–326,504–506`.

### F13. Mobile inventory and profile layouts lose important context

**Browser · 390 px.** The fixed 64 px rail and page padding leave about 292 px for tables. Assets, People and Software scrolled internally at about 691, 669 and 747 px respectively. The initial Assets view showed a checkbox and name but no status or assignee. Scrolling across separates the values from the device. On a person with an assigned laptop the whole document became 430 px wide. In Attachments the upload prompt wrapped to six short lines beside the type selector.

**Fix:** constrain grid children with `min-w-0`, contain person tables like the inventory table, and stack the upload prompt, labeled type and file input when the panel is narrow. For inventory, keep a bounded linked identity in view, with status and holder available without a long horizontal pan. Use the actual container width, not only the viewport breakpoint. A compact mobile navigation disclosure could reclaim rail space; test that separately. Keep native table headers and full data available.

**References:** `templates/base.html:61,130–141`, `templates/partials/assets_table.html:107–145`, `templates/partials/people_table.html:56–76`, `templates/partials/licenses_table.html:6–26`, `templates/person_detail.html:25–44,56–98`, `templates/partials/asset_tab_attachments.html:21–33`.

### F14. Small text is too faint on both primary surfaces

**Browser + axe-core.** Light-mode inactive asset filters and header descriptions use `#71717a` on `#eef4f6` (4.35:1). Dark asset details use `#71717a` on `#18181b` (3.66:1) for labels such as Serial number, Warranty expires and End of life. These are 12–14 px operational text, below the WCAG AA 4.5:1 threshold for normal text. Dark mode makes the value visible but its meaning harder to scan.

**Fix:** use a darker existing neutral on the pale canvas and a lighter one on dark cards, for example zinc-600 and dark zinc-400 respectively. Apply by surface, not a global replacement. Check computed ratios on selected, hover and alternate sidebar backgrounds. Retain subdued borders and text labels on badges; more saturation is unnecessary.

**References:** `tailwind/input.css:101–130`, `templates/base.html:133–135`, `templates/asset_detail.html:101–108,122–123`, `templates/partials/assets_table.html:60–68`.

### F15. Visible labels and dynamic errors are not consistently connected

**Browser + source · People, Software, Admin, Account.** Axe flagged unnamed Contract type, Billing cycle and Role selects and unlabeled account controls. Several labels sit beside inputs without matching `for` and `id`. The shared field-error macro outputs a paragraph without an ID. A keyboard or screen-reader user may encounter a value without its purpose or miss why validation failed.

**Fix:** reuse the asset form's paired labels. Give compact filters stable accessible names, including after a value replaces “All…”. Link hints and errors with `aria-describedby`, mark invalid controls, and focus the first invalid field or a linked error summary after failed submission. Include the attachment type and file controls in the pass. Verify accessible names and error announcements after swaps, not just on first render.

**References:** `templates/people_list.html:26–38`, `templates/licenses_list.html:21–37`, `templates/partials/admin_tab_users.html:15–26`, `templates/partials/account_profile.html:19–26`, `templates/partials/account_password.html:16–28`, `templates/partials/_macros.html:207–209`, `templates/asset_form.html:11,30–38`.

### F16. Disabled AI import still accepts work it cannot process

**Browser · Assets → AI import, AI disabled.** The modal explains that AI is not enabled only after the editable invoice area. Generate draft is active. Submitting sample text returned 404 and replaced the input with a configuration message and Close. The same workflow asks for potentially sensitive document text before it can help.

**Fix:** use the existing configuration predicate before offering the workflow. Hide the action when unavailable or show a setup explanation instead of a form. When enabled, keep the provider disclosure before input and retain the editable review step. On recoverable errors preserve the draft in the current interaction, not persistent browser storage.

**References:** `templates/assets_list.html:9–16`, `templates/partials/ai_import_modal.html:13–40`, `app/web/assets.py:300–306,335–360`.

### F17. The public QR flow promises notification it cannot verify

**Browser + source · `/t/{asset_tag}`, signed out.** With no company or organization configured, the page said “This device is owned by its registered owner” and asked me to contact them without a contact route. Expanding the report placed optional fields before the focused button; the next Tab went to Asset page, which led to login. A report with no webhook subscribers still said “The IT team has been notified.” The route commits a report, but the optional asynchronous event does not prove delivery.

**Fix:** omit the fallback ownership sentence and invite a report directly. Label the optional fields, move focus into the expanded section, and label the private link “Staff sign in”. Confirm only “Report received” and explain that contact details enable follow-up. Keep the current privacy boundary and duplicate-report protection. Test anonymous submission, a repeat scan and an installation without webhooks.

**References:** `templates/public_asset.html:27–68`, `app/web/public.py:49–53,86–112`, `app/services/webhooks.py:366–388`.

## Design suggestions, not verified defects

**Light copy and decoration pass.** The product already has a coherent teal accent, restrained panels and legible inventory typography. The best visual improvement is to spend more of the first screen on decisions. These changes need a side-by-side task check before adoption.

| Priority | Screen and evidence | Suggested change and intended benefit |
|---|---|---|
| P2 | Dashboard, `templates/dashboard.html:9–42` | Four equally large numbers lead, Retired sits alone on a separate line, and actionable dates get small counts below. Test putting Needs attention first for returning operators, with Total assets as the leading inventory figure and status links on one quieter line. Keep the linked counts. Replace “Past EOL” plus its explanation with “Past end of life” and drop the repeated “View →” if the whole row still reads as a link (Unslop U21, U23). |
| P2 | Assets, `templates/assets_list.html:8–63`, `templates/partials/assets_table.html:60–68`, `tailwind/input.css:108–113` | At 1366 × 820, the first data row starts around y = 333 and six complete rows fit. Bring Filters onto the search line when space permits. Keep New asset primary; group occasional imports on narrow widths. Keep one category glyph rather than the repeated tinted device tile and Type icon (U11). Compare rows visible and time to find a tag using the existing compact preference before changing density globally. |
| P2 | Lists, `templates/partials/assets_table.html:149–155`, `templates/partials/people_table.html:79–86`, `templates/partials/licenses_table.html:46–51`, `templates/dashboard.html:63` | Separate an empty installation from a filter miss. Offer “Add your first asset” or Import CSV to admins on an empty list, neutral guidance to viewers, and “No matching assets” with Clear filters for searches. Reuse the dashboard's role check. |
| P3 | Shell and Integrations, `templates/base.html:132–137`, `templates/integrations.html:9–12,76–94` | Remove inherited section descriptions on create/edit/detail pages. “Your people and the equipment they use” adds nothing under a person's name. On empty Integrations keep the useful provider explanation and one Add integration action, not two competing primary buttons and an empty history table. Show history when there are runs. |
| P3 | Software, `templates/partials/licenses_table.html:30–44`, `templates/license_detail.html:51–55`, `app/services/stats.py:35–38` | **Source observation:** amber uses only an upper date bound, whereas the dashboard counts active upcoming renewals. A past date can show a negative day count. Distinguish “Overdue by 3 days” from “Due in 3 days” and mute inactive records. Agree on overdue policy before changing dashboard totals. Right-align comparable amounts and use tabular digits; keep currency visible. |

## Regression checks for the next pass

1. **Guard saved outcomes first.** Extend `tests/test_bulk_actions.py`, `tests/test_export.py`, `tests/test_licenses.py` and `tests/test_web.py` for scope, role defaults and billing. Pair service assertions with the browser sequences in F1–F5; server tests alone cannot see a stale hidden select or a click inside a debounce window.
2. **Check interaction state.** With 25+ rows, two same-name employees and delayed responses, run search → export → paginate → open → reassign → correct an error → return. Check focus, selection, visible messages and URL after each swap. Repeat read-only navigation as a viewer.
3. **Check the rendered result.** Compare desktop, 390 px, tablet and short landscape views with long names and identifiers, compact rows on/off, light/dark and 200% zoom. Confirm no page-wide overflow, clipped controls or hidden identifiers. Use a keyboard and a real screen reader for the modal, tabs, dynamic feedback and the public report. Print and scan a real QR label separately.
