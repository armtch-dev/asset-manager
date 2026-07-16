# MS365 Email Notifications — Scoping Document

**Research date: 2026-07-16.** Microsoft guidance in this area shifts often (the SMTP AUTH
deprecation timeline changed as recently as January 2026) — re-verify links before implementing.

Goal: send event-driven notification emails (asset assigned, license renewal due, sync failed, …)
from a dedicated M365 mailbox (e.g. `it-assets@<tenant>`), as a second delivery channel beside the
planned n8n webhooks (PLAN.md §13.6). The owner asked specifically about "SMTP OAuth for MS365";
both viable approaches are compared below.

## 1. The two viable approaches

### 1a. Microsoft Graph `sendMail` (recommended)

`POST /v1.0/users/{sender-upn}/sendMail` with an app-only token — the same MSAL
client-credentials flow the Intune connector already uses (`app/integrations/intune.py`),
just with a different permission.

- **Permission**: application permission **`Mail.Send`** (verified current, listed as least-privileged
  for this API — [user: sendMail](https://learn.microsoft.com/en-us/graph/api/user-sendmail?view=graph-rest-1.0)).
  Application permissions always require **tenant admin consent**.
- **Single-mailbox restriction**: unscoped `Mail.Send` allows sending as *any* user in the tenant.
  The current mechanism to scope it is **RBAC for Applications in Exchange Online**
  ([docs](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac)), which
  **replaces** the older `New-ApplicationAccessPolicy` — Microsoft now labels Application Access
  Policies "[legacy](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-access-policies)"
  and says new configurations should not use them. With RBAC you assign the Exchange role
  **`Application Mail.Send`** to the app's service principal, scoped to a management scope containing
  only the sender mailbox — and you then *do not* grant unscoped `Mail.Send` in Entra at all
  (Entra grants and Exchange RBAC grants are a **union**; leaving the Entra grant in place defeats
  the scoping). See §2 for the cmdlets. Caveat: RBAC changes take 30 min–2 h to propagate
  (permission cache); `Test-ServicePrincipalAuthorization` bypasses the cache for testing.
- **Throttling** ([Graph service-specific limits](https://learn.microsoft.com/en-us/graph/throttling-limits)):
  10,000 requests / 10 min and 4 concurrent requests per mailbox+app pair — irrelevant at this
  app's volume. The real ceilings are Exchange Online sending limits
  ([service description](https://learn.microsoft.com/en-us/office365/servicedescriptions/exchange-online-service-description/exchange-online-limits)):
  10,000 recipients/day and 30 messages/min per mailbox, which apply identically to Graph and SMTP.
  Handle HTTP 429 + `Retry-After`. `sendMail` returns `202 Accepted` (acceptance, not delivery).
- **Licensing**: the sender must be a real licensed mailbox (a shared mailbox works but is
  license-free only for delegated access; app-only sending from it works in practice but Microsoft's
  supported path is a licensed mailbox — cheapest Exchange Online Plan 1 is fine).

### 1b. SMTP AUTH with OAuth 2.0 (SASL XOAUTH2)

`smtp.office365.com:587`, STARTTLS, `AUTH XOAUTH2` with an app-only token for scope
`https://outlook.office365.com/.default`
([Authenticate an IMAP, POP or SMTP connection using OAuth](https://learn.microsoft.com/en-us/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth)).

- **Status in 2026** ([Exchange Team update, Jan 27 2026](https://techcommunity.microsoft.com/blog/exchange/updated-exchange-online-smtp-auth-basic-authentication-deprecation-timeline/4489835)):
  what is being retired is **basic auth** SMTP AUTH, not the protocol. Timeline: behavior unchanged
  through Dec 2026 → basic auth **disabled by default for existing tenants end of Dec 2026**
  (admins can re-enable) → **unavailable by default for new tenants created after Dec 2026** →
  final removal date to be announced H2 2027. **OAuth SMTP AUTH remains supported** as the
  long-term path; Microsoft's stated preference for programmatic senders is still Graph `sendMail`.
- **Permission**: the *application* permission for client-credentials SMTP is
  **`SMTP.SendAsApp`** (the `SMTP.Send` scope name is the *delegated* variant — a common confusion).
  Admin consent required.
- **Extra Exchange-side setup** (not needed for Graph): register the service principal in Exchange
  (`New-ServicePrincipal`) *and* grant it mailbox access — either `Add-MailboxPermission … -AccessRights FullAccess`
  (broader than "send"!) or an RBAC `Application SMTP.SendAsApp` role assignment.
- **SMTP AUTH enablement** ([enable/disable SMTP AUTH](https://learn.microsoft.com/en-us/exchange/clients-and-mobile-in-exchange-online/authenticated-client-smtp-submission)):
  must be enabled at the org level (`Set-TransportConfig -SmtpClientAuthenticationDisabled $false`)
  or per-mailbox override (`Set-CASMailbox <sender> -SmtpClientAuthenticationDisabled $false`).
  **Security defaults disable SMTP AUTH entirely** — and new tenants ship with security defaults on,
  so on a new/hardened tenant SMTP AUTH is effectively off by default and per-mailbox re-enablement
  (plus possibly weakening security defaults / authentication policies) is required. Microsoft
  explicitly recommends keeping SMTP AUTH disabled org-wide.

## 2. Azure/Entra app-registration checklist

Reuse question: the existing Intune app registration *could* carry `Mail.Send`, but a **separate
registration** is cleaner (independent secret rotation, and RBAC scoping is per-service-principal).

**Graph sendMail path**
- [ ] Entra admin center → App registrations → New registration (e.g. `asset-manager-mail`); no redirect URI.
- [ ] Create a client secret; record tenant ID, client ID, secret.
- [ ] Do **not** grant `Mail.Send` in Entra (see union caveat above). Instead, in Exchange Online PowerShell:
  - [ ] `New-ServicePrincipal -AppId <appId> -ObjectId <enterprise-app object id>` (Object ID from **Enterprise applications**, not App registrations)
  - [ ] `New-ManagementScope -Name "AssetManagerSender" -RecipientRestrictionFilter "PrimarySmtpAddress -eq 'it-assets@<tenant>'"`
  - [ ] `New-ManagementRoleAssignment -App <objectId> -Role "Application Mail.Send" -CustomResourceScope "AssetManagerSender"`
  - [ ] Verify: `Test-ServicePrincipalAuthorization -Identity <objectId> -Resource it-assets@<tenant>` (expect `InScope: True`)
- [ ] (Simpler-but-broader alternative: grant `Mail.Send` in Entra + admin consent, skip RBAC — app can then send as anyone. Not recommended.)
- [ ] Create/license the sender mailbox.

**SMTP OAuth path** — all of the registration/secret steps above, plus:
- [ ] API permissions → Office 365 Exchange Online → Application → **`SMTP.SendAsApp`** → grant admin consent.
- [ ] `New-ServicePrincipal …` (as above), then `Add-MailboxPermission -Identity it-assets@<tenant> -User <objectId> -AccessRights FullAccess` (or RBAC `Application SMTP.SendAsApp` assignment).
- [ ] Ensure SMTP AUTH enabled for the sender: `Set-CASMailbox it-assets@<tenant> -SmtpClientAuthenticationDisabled $false` (and check security defaults / authentication policies don't block it).

## 3. Changes in this codebase

- **Dependencies: none.** Graph is plain `httpx` POST + `msal` token (both already in
  `requirements.txt`); SMTP would use stdlib `smtplib` with a hand-rolled XOAUTH2 string.
- **`app/services/notifications/email.py`** (or `app/notifications/email.py`): token acquisition
  (lift `acquire_token()` from `app/integrations/intune.py` into a shared helper), `send_email(to, subject, html)`,
  429/`Retry-After` handling.
- **Config**: settings stored like existing integrations — Fernet-encrypted via
  `encrypt_settings`/`decrypt_settings` (`app/services/integrations.py`), not env vars: `tenant_id`,
  `client_id`, `client_secret`, `sender_address`, `enabled`. Keys: `MAIL_*` naming consistent with
  connector settings.
- **Admin UI**: an "Email" tab beside the planned Webhooks tab (`app/web/settings.py` /
  `templates/settings.html`) — configure, secrets masked, "Send test email" button (mirrors the
  existing integration "Test connection" pattern).
- **Templates**: Jinja2 is already installed; add `templates/email/` (base layout + one template per
  event) rendered from the same event payloads defined in PLAN.md §13.6.
- **Delivery + retry**: email becomes a **second subscriber on the same event bus** being built for
  webhooks — same post-commit emission, same daemon-thread pool, same 3-attempts/backoff and
  delivery-log pattern (reuse or generalize `webhook_delivery` into a `notification_delivery` with a
  channel column). Failures never affect the originating request.
- **Tests**: unit tests with mocked httpx/MSAL (existing `tests/test_integrations_api.py` patterns), template render tests.

## 4. Effort estimate & recommendation

| Work item | Graph sendMail | SMTP OAuth |
|---|---|---|
| Auth + send service | 0.5 d (reuses MSAL pattern) | 1 d (XOAUTH2 by hand, smtplib quirks, thread-safety) |
| Event wiring + retry (atop webhook bus) | 0.5 d | 0.5 d |
| Admin UI + test-send | 0.5 d | 0.5 d |
| Templates (base + ~5 events) | 0.5 d | 0.5 d |
| Testing + docs (incl. admin checklist) | 0.5 d | 1 d (more failure modes: 535 5.7.3 auth errors are common and opaque) |
| **Total dev** | **~2.5 days (18–20 h)** | **~3.5–4.5 days (28–36 h)** |
| Tenant admin setup | ~1 h | ~1–2 h + policy friction (SMTP AUTH enablement vs. security defaults) |

**Recommendation: Graph `sendMail`.** It's Microsoft's stated strategic path, uses the exact
client-credentials/MSAL pattern already proven in the Intune connector, needs zero new dependencies,
has cleaner least-privilege scoping (RBAC `Application Mail.Send` on one mailbox vs. `FullAccess`
mailbox permission for SMTP), and avoids betting on a protocol whose basic-auth variant is being
dismantled through 2026–2027 and whose OAuth variant fights against security defaults. Choose SMTP
OAuth only if a hard requirement appears to route through an existing SMTP relay/appliance path.

## 5. Security notes

- **Least privilege**: no Entra-wide `Mail.Send` grant; Exchange RBAC assignment scoped to the one
  sender mailbox. Remember grants are a union — an Entra grant would silently un-scope the app.
  Re-run `Test-ServicePrincipalAuthorization` after changes; expect up to 2 h cache lag.
- **Secrets**: client secret stored Fernet-encrypted in the DB like other integration secrets, masked
  in the UI, never logged. Separate app registration = separate blast radius and rotation schedule
  from the Intune credentials; calendar a secret-expiry reminder (Entra secrets max 24 months).
- **Token failure** (expired secret, revoked consent, deleted SP): MSAL raises at acquire time —
  the notification worker must catch it, mark the delivery failed in the delivery log, surface a
  visible "email channel unhealthy" state in the admin UI, and never block or fail the originating
  request. Don't retry auth failures on the normal backoff (they won't self-heal); alert instead.
- **429/throttling**: honor `Retry-After`; at this app's volume only the 30 msg/min mailbox limit is
  plausibly reachable (bulk imports) — coalesce or queue rather than fan out per row.

### Verified sources
- [user: sendMail — Graph v1.0 reference](https://learn.microsoft.com/en-us/graph/api/user-sendmail?view=graph-rest-1.0)
- [RBAC for Applications in Exchange Online](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac) · [Application Access Policies (legacy)](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-access-policies)
- [Graph service-specific throttling limits](https://learn.microsoft.com/en-us/graph/throttling-limits) · [Exchange Online limits](https://learn.microsoft.com/en-us/office365/servicedescriptions/exchange-online-service-description/exchange-online-limits)
- [Authenticate an IMAP, POP or SMTP connection using OAuth](https://learn.microsoft.com/en-us/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth)
- [Enable or disable SMTP AUTH in Exchange Online](https://learn.microsoft.com/en-us/exchange/clients-and-mobile-in-exchange-online/authenticated-client-smtp-submission)
- [Updated Exchange Online SMTP AUTH basic auth deprecation timeline (Exchange Team, Jan 27 2026)](https://techcommunity.microsoft.com/blog/exchange/updated-exchange-online-smtp-auth-basic-authentication-deprecation-timeline/4489835)
