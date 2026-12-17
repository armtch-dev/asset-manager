# Claude remote MCP connector: diagnosis and repair plan

Baseline: `v1.3.7` (`cc9d253`). Target: a 1.3.x patch if changes are warranted. Claude reports “Couldn’t find an MCP server at this URL.” The failing public URL and edge responses are unknown. Do not assume the client used GET or that OAuth failed.

## 1.3.8 verification record

Implemented locally. Both full suites passed (1,229 tests each on SQLite and PostgreSQL), along with three JavaScript tests, application/test Ruff checks, Compose validation and the Tailwind build. The local arm64 production image passed both configurations and a synthetic OAuth flow through all 14 tool listings and read-only identity verification. Chromium and WebKit covered the admin and viewer consent screens at 375 and 1280 pixels over local HTTPS. No public Claude session was attempted; operator confirmation is outstanding.

The single-resource policy accepts an omitted resource but rejects a different or repeated target. Credential hashes include the canonical resource. Existing OAuth users must reconnect after upgrading or changing origins. No database schema change or static API-token rotation is required.

## Reproduction and decision gate

The published arm64 image was started with a disposable database and no external network. Its health endpoint passed. The following requests used no credentials. The enabled case simulated HTTPS forwarding for `assets.example.com`.

| Request | Default settings | MCP enabled, public HTTPS BASE_URL |
|---|---|---|
| `POST /mcp` (JSON-RPC initialize) | 404 HTML | 401 with Bearer `resource_metadata` URL |
| `GET /mcp` | 404 HTML | 405, no event stream |
| `POST /mcp/` | 404 HTML | 307 to `/mcp` |
| `GET /.well-known/oauth-protected-resource/mcp` | 404 HTML | 200 JSON |
| `GET /.well-known/oauth-protected-resource` | 404 HTML | 200 JSON |
| `GET /.well-known/oauth-authorization-server` | 404 HTML | 200 JSON |

Baseline: 86 tests selected by `pytest -q -k 'mcp or oauth'` passed. These tests and the image check do not demonstrate public reachability or a successful Claude connection.

**Operator check:** Enter the public HTTPS origin below without a path or trailing slash. Use the canonical URL ending in `/mcp` in Claude. Run from outside the private network, without credentials or redirect following. Do not share cookies, tokens, authorization codes or full logs.

```sh
origin=https://assets.example.com
curl -sS -i "$origin/mcp" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"setup-check","version":"1"}}}'
curl -sS -i "$origin/.well-known/oauth-protected-resource/mcp"
curl -sS -i "$origin/.well-known/oauth-authorization-server"
```

Compare status, content type, challenge and advertised origins with the table. If disabled, set `MCP_ENABLED: "true"` and `BASE_URL: https://assets.example.com` on the application service and recreate it. A Compose `.env` value alone is insufficient unless passed to the container. With the supplied Compose service, after saving the environment settings, run `docker compose up -d --force-recreate app` during a maintenance window. Check the running settings without dumping secrets:

```sh
docker compose exec -T app printenv MCP_ENABLED BASE_URL
```

If configured, `ALLOWED_HOSTS` must include the public hostname. For redirects, HTML challenges, TLS errors or mismatched origins, resolve routing before changing MCP code. Preserve app authentication. Do not relax global proxy protections. If discovery matches, correlate a new Claude attempt with sanitized method/path/status entries to locate the first failed step.

## Astra high review: findings and implementation handoff

Keep stateless Streamable HTTP, OAuth with dynamic client registration (DCR) and PKCE, static API tokens and all 14 tool names. A 405 on GET is valid; do not add anonymous access, SSE or a new dependency to fix a discovery error. The security and tool findings below are independent of that error.

Each task is a separate small-agent assignment. Read `PLAN.md` and the MCP Builder skill first. Use synthetic fixtures only. Report changed files, test results and remaining gaps. No live requests or publication. Agree on a canonical public-origin helper before parallel work; avoid overlapping edits to shared tests.

### 1. Sol — reproduce the connector handshake first

- [x] **S1. Deployment contract.** In `tests/test_deploy_settings.py`, `tests/test_mcp_server.py` and `tests/test_oauth.py`, assert the matrix above without following redirects. Use a fixed `https://assets.example.com` and verify complete advertised URLs, not paths derived from the implementation. Assert `Allow: POST` on GET and a valid resource challenge on POST.
- [x] **S2. Authenticated lifecycle.** Follow discovery → DCR → sign-in and consent → PKCE exchange → initialize → initialized notification → `tools/list` → `check_connection`. Assert negotiated protocol headers, server identity, tools capability, notification status for the tested revision, 14 tools and correct actor. Retain API-token coverage. Hand off the tests and any failing step to Terra and Sonnet.

### 2A. Terra — deployment and operator experience (after S1)

- [x] **T1. Configuration.** `app/config.py`, `app/web/admin.py:83–88`, `templates/partials/admin_tab_tokens.html:80–100`, `tests/test_deploy_settings.py`. Distinguish disabled, local/misconfigured and configured for public use. Warn about localhost, HTTP, invalid hosts, paths, query strings, fragments, incompatible ports and host restrictions. Preserve local development. A configured URL is not a reachability test. Require the displayed URL to match discovery (`app/web/oauth.py:54–110`).
- [x] **T2. Setup.** Replace the one-variable restart instructions (`README.md:466–516`, `docker-compose.yml:30–39`, `docker/entrypoint.sh` comments). Include the matrix and recreation step above, public DNS/IPv4 and HTTPS 443, trusted forwarding and preservation of public Host, Authorization and WWW-Authenticate. Route `/mcp`, `/.well-known/`, `/oauth/` and browser sign-in correctly. Document OAuth automatic registration, and distinguish bearer credentials from client secrets. Test from a clean configuration.

### 2B. Sonnet — authorization and tool contracts (after S2)

- [x] **N1. Restrict OAuth audience.** `app/api/deps.py:31–50` currently accepts MCP OAuth credentials across REST, including routes outside the tool set. Restrict them to MCP and trusted in-process tool calls, never a client-supplied header. Validate the canonical MCP resource at authorization, exchange and refresh (`app/web/oauth.py`); document single-resource behavior if omitted. Decide how to handle existing grants and whether persistence needs migration before changing models. Replace the direct REST success assertion at `tests/test_oauth.py:367–371`. Verify direct REST rejection, unchanged API-token/session access, correct audit actor and roles. Flag this compatibility change in release notes.
- [x] **N2. Consent and Origin.** `app/services/oauth.py:38–55,91–110` defaults to write. Use read for absent scope, reject unsupported-only requests, show the registered callback hostname in `templates/oauth_consent.html`, allow explicit role-bounded write approval and prevent escalation on refresh. `app/mcp_server.py:1513–1518` disables SDK origin checks. Validate supplied origins against trusted configuration; absent or trusted Origin works, untrusted returns 403. Keep Host checks, 2FA, replay protection, rotation and revocation tests.
- [x] **N3. Tool accuracy.** Align `app/mcp_server.py` search descriptions and sort examples with `app/services/assets.py`; match tag, serial, model and currency limits to `app/schemas/assets.py` and `common.py`. Document admin-only lost/stolen reports (`app/api/reports.py`). Mark whole-object custom-field replacement as potentially destructive. Test tool schemas, permissions and example values against REST. Hand off wording to Terra for README consistency.

### 3. Sol — independent integration gate (after T1–T2 and N1–N3)

- [x] Run `.venv/bin/pytest -q tests/test_mcp_server.py tests/test_oauth.py tests/test_deploy_settings.py -rs` and confirm no SDK-related skips. Run full SQLite and disposable PostgreSQL suites, Ruff and UI checks. Build a clean image, repeat both configurations and exercise the authenticated lifecycle with temporary inventory. Verify viewer grants cannot write or access admin-only data.
- [x] Record what passed locally versus what the operator confirmed in Claude. If still failing, collect only sanitized status codes, request paths without queries, UTC time, version, edge/application comparison and Claude reference ID. Do not call the hosted issue resolved without a successful remote connection.

References: [Claude troubleshooting](https://claude.com/docs/connectors/building/troubleshooting), [Claude authentication](https://claude.com/docs/connectors/building/authentication), [MCP transport](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports), [MCP authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization), [Compose restart limitations](https://docs.docker.com/reference/cli/docker/compose/restart/).
