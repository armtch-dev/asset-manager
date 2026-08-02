# Asset Manager MCP server

An [MCP](https://modelcontextprotocol.io) server that lets an LLM client — Claude Desktop,
Claude Code, or anything else that speaks MCP — read and update your self-hosted
[Asset Manager](../README.md) instance.

It is a **standalone package**: it runs on your machine, talks to your deployment over its
public REST API (`/api/v1`) with a bearer token, and shares no code, no database access, and
no dependencies with the application container. Nothing has to be installed on the server.

## What it can do

| Tool | |
|---|---|
| `check_connection` | Verify the URL/token and report the token's role (`admin` or `viewer`). |
| `list_categories_and_lookups` | All categories, locations, vendors and companies with their ids. |
| `search_assets` | Search/filter the inventory by text, status, category, assignee, location, company, vendor, condition, source, brand; paginated. |
| `get_asset` | One asset in full, optionally with its assignment chain and audit trail. |
| `create_asset` | Add an asset. |
| `update_asset` | Partial update of any asset field. |
| `assign_asset` | Hand an unassigned asset to a person. |
| `return_asset` | Take an assigned asset back into stock. |
| `reassign_asset` | Hand an assigned asset straight to a different person. |
| `search_people` | Search the people directory (this is how names become ids). |
| `get_person` | One person's full record. |
| `get_dashboard_stats` | Totals, per-category counts, EOL forecast, recent activity. |
| `list_stolen_reports` | Lost/stolen device reports filed from the public QR pages. |
| `dismiss_stolen_report` | Close every open report for an asset. |

Responses are compact JSON with null fields stripped. List tools return trimmed summaries;
`get_asset` / `get_person` return the complete record.

## Configuration

Two environment variables, both required:

| Variable | Example | |
|---|---|---|
| `ASSET_MANAGER_URL` | `https://assets.example.com` | Base URL of your instance. A trailing `/` or `/api/v1` is tolerated. |
| `ASSET_MANAGER_TOKEN` | `am_live_…` | A static API token — create it in the app under **Admin → API tokens**; it is shown once. |

**The token's role is the permission model.** A `viewer` token gives you a read-only
server: the write tools still appear, but the API refuses them and the tool reports the
403 with an explanation. Use an `admin` token only if you want the model to be able to
create, update, assign, and dismiss. The token is sent in an `Authorization` header and is
never logged or included in any tool output.

## Install and run

The server speaks **stdio** — MCP clients launch it as a subprocess, so you normally do not
run it by hand. Any of these work:

```sh
# No install (recommended) — uvx fetches and runs it on demand:
uvx --from ./mcp-server asset-manager-mcp

# Isolated install:
pipx install ./mcp-server

# Into the current environment:
pip install ./mcp-server
```

Once published to PyPI, `uvx asset-manager-mcp` and `pipx install asset-manager-mcp` work
without the path. To hack on it, use an editable install: `pip install -e ./mcp-server`.

A quick smoke test from a shell (it will block waiting for MCP protocol traffic on stdin,
which is the correct behaviour — Ctrl-C out):

```sh
ASSET_MANAGER_URL=https://assets.example.com ASSET_MANAGER_TOKEN=… asset-manager-mcp
```

## Claude Desktop

Edit `claude_desktop_config.json` (macOS:
`~/Library/Application Support/Claude/claude_desktop_config.json`; Windows:
`%APPDATA%\Claude\claude_desktop_config.json`) and restart Claude Desktop:

```json
{
  "mcpServers": {
    "asset-manager": {
      "command": "uvx",
      "args": ["asset-manager-mcp"],
      "env": {
        "ASSET_MANAGER_URL": "https://assets.example.com",
        "ASSET_MANAGER_TOKEN": "your-api-token"
      }
    }
  }
}
```

Running from a checkout instead of PyPI:

```json
{
  "mcpServers": {
    "asset-manager": {
      "command": "uvx",
      "args": ["--from", "/path/to/asset-manager/mcp-server", "asset-manager-mcp"],
      "env": {
        "ASSET_MANAGER_URL": "https://assets.example.com",
        "ASSET_MANAGER_TOKEN": "your-api-token"
      }
    }
  }
}
```

## Claude Code

```sh
claude mcp add asset-manager \
  --env ASSET_MANAGER_URL=https://assets.example.com \
  --env ASSET_MANAGER_TOKEN=your-api-token \
  -- uvx asset-manager-mcp
```

…or commit the equivalent to `.mcp.json` in a project so the whole team picks it up:

```json
{
  "mcpServers": {
    "asset-manager": {
      "command": "uvx",
      "args": ["asset-manager-mcp"],
      "env": {
        "ASSET_MANAGER_URL": "https://assets.example.com",
        "ASSET_MANAGER_TOKEN": "your-api-token"
      }
    }
  }
}
```

Verify with `/mcp` in Claude Code, or by asking the model to run `check_connection`.

## Examples

- *"Which laptops are unassigned in the Berlin office?"* —
  `list_categories_and_lookups` → `search_assets(category_id=…, location_id=…, status="in_stock")`
- *"Dana is leaving; what does she have and can you return it all?"* —
  `search_people(q="Dana")` → `search_assets(assigned_to=…)` → `return_asset` per asset
- *"Register the new MacBook and give it to Sam"* —
  `create_asset(...)` → `search_people(q="Sam")` → `assign_asset(...)`

## Troubleshooting

| Symptom | Cause |
|---|---|
| `ASSET_MANAGER_URL is not set` | The client did not pass `env`; check the config snippet above. |
| `The API rejected ASSET_MANAGER_TOKEN` (401) | Token wrong, revoked, or expired — issue a new one. |
| `needs an admin-role API token` (403) | You configured a viewer token; that is read-only by design. |
| `Could not reach Asset Manager at …` | Wrong URL, or the instance is not reachable from this machine (VPN, firewall). |
| `returned a non-JSON body` | The URL points at a proxy or SSO login page rather than the app. |

## Development

```sh
pip install -e ./mcp-server            # from the repository root
ruff check mcp-server
pytest tests/test_mcp_server.py        # transport-level tests, no network
```

The tests fake the API with `httpx.MockTransport` via the `_TRANSPORT` seam in
`server.py`, so they exercise real request building and error mapping without a running
instance.

## License

[AGPL-3.0](../LICENSE), same as the application.
