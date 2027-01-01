# odoo-mcp

MCP server for Odoo. Gives Claude (or any other MCP client) controlled
access to one or more Odoo instances via XML-RPC. Built for
multi-environment setups (typically prod + dev).

**Status:** Phases 1–3 are implemented and **verified working end-to-end**
against a self-hosted Odoo 19 instance — read tools, write_safe + audit log,
write_critical with confirm + idempotency. The full smoke-test
(search → create draft → preview-post → confirmed-post → reverse via the
in-Odoo wizard) succeeded over stdio MCP through Claude Code.
Phase 4 polish (CHANGELOG, container image, integration tests) is planned —
see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Quick start

```bash
git clone https://github.com/molnkontakt/odoo-mcp.git
cd odoo-mcp
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,images]"

# Set credentials in the environment (or a .env file via direnv/dotenv-cli).
# Every ODOO_<NAME>_URL defines an instance "<name>" (prod, dev, or anything else);
# the set is discovered at start-up and exposed as the `instance` enum of every tool.
export ODOO_DEV_URL=https://odoo-dev.example.com
export ODOO_DEV_DB=odoo
export ODOO_DEV_USER=user@example.com
export ODOO_DEV_PASSWORD=...
# A third instance, gated like prod (odoo:prod scope over HTTP):
export ODOO_ACME_URL=https://odoo.acme.example
export ODOO_ACME_DB=odoo
export ODOO_ACME_USER=...
export ODOO_ACME_PASSWORD=...
export ODOO_ACME_PRODUCTION=1
# Optional, per instance: extra models the generic read tools may reach on this
# instance only (exact names, comma-separated; read-only, denylist still wins).
export ODOO_ACME_EXTRA_READ_MODELS=acme.budget,acme.budget.line

# Optional — turn on audit logging
export MCP_AUDIT_DB_URL=postgresql://user:pass@host/dbname

# Run locally (stdio transport)
odoo-mcp
```

## Wire it into Claude Code

```bash
claude mcp add odoo -- odoo-mcp
```

## Remote clients (claude.ai, Claude Desktop)

Set `MCP_TRANSPORT=http` to serve Streamable HTTP instead of stdio, and point
clients at `https://<host>/mcp`. That transport requires OAuth — token
verification against your IdP's JWKS, RFC 9728 protected-resource metadata so
web clients can discover the login, and per-tier scopes (`odoo:read`,
`odoo:write`, `odoo:critical`, plus `odoo:prod` to touch the production
ledger). The server refuses to serve HTTP anonymously.

Use `MCP_AUTH_MODE=oauth-proxy` for Claude clients: they self-register through
Dynamic Client Registration, which most IdPs (Authentik among them) do not
offer, so the server fronts the IdP with a DCR endpoint and runs the real flow
upstream with its own credentials. `MCP_AUTH_MODE=oauth` is the plain
resource-server mode for callers that already hold a token. With Microsoft Entra ID as the identity provider, use `MCP_AUTH_MODE=entra` (see docs/DEPLOY.md).

The OAuth endpoints (`/register`, `/token`, `/authorize`) are rate-limited per client IP
(`MCP_RATELIMIT_PER_MINUTE`, default 30; `MCP_TRUST_FORWARDED_FOR=1` behind a proxy you control).

The caller's identity from the token is what lands in the audit log; the Odoo
hop still uses one service account, since Odoo does not accept OIDC tokens over
XML-RPC. See [docs/DEPLOY.md](docs/DEPLOY.md#4-remote-streamable-http--oauth).

## Tools

See [docs/TOOLS.md](docs/TOOLS.md) for the complete reference.

Three tiers:

- **read**: free, no confirmation, not audit-logged
- **write_safe**: creates drafts only, audit-logged when configured,
  validated against built-in and pluggable rules. Calendar events and to-dos
  are written by curated tools that do not mail attendees or assignees unless
  asked (`notify=true` on the calendar tools)
- **write_critical**: requires `confirm=True`. First call without `confirm`
  returns a preview + validator outcome so the user can sanity-check
  before authorizing. Optional `idempotency_key` for replay-safety.

## Validators

Each write tool runs its payload through a registry of validators before
calling Odoo. Built-ins (always on):

- **Balance** — debit total equals credit total (Decimal-precise)
- **AccountsExist** — every `account_code` resolves on the instance
- **TaxTagsExist** — every tag code resolves on the instance

Plug in domain-specific validators via the `MCP_VALIDATORS_PATH` env var
(colon-separated list of importable Python modules). Each module's
`register(registry)` is called at startup.

## Audit logging

Set `MCP_AUDIT_DB_URL` to a PostgreSQL URL to record every write_safe
call to a `mcp_audit` table (auto-created). Read tools are not logged.
When the env var is absent, audit logging silently no-ops — no Postgres
needed for local development.

## Requirements

- Python 3.11+
- FastMCP
- Odoo 16+ with XML-RPC enabled (default on all self-hosted installations)
  and the *Invoicing/Accounting* app (`account`). Every other Odoo module is
  optional — see [Optional Odoo modules](#optional-odoo-modules)
- (Optional) PostgreSQL for audit logging
- (Optional) A secret manager such as Phase or Vault for credentials

## Optional Odoo modules

The server does not assume a particular set of Odoo apps beyond `account`.
Tools that depend on something else probe for it and say so when it is
missing, instead of surfacing an XML-RPC fault:

| Odoo module | What it enables | Without it |
|---|---|---|
| `hr_expense` (Expenses app) | `odoo_create_expense`, `odoo_list_employees`, `odoo_list_expense_categories` | those three tools answer "module not installed"; everything else works |
| `calendar` (Calendar app) | `odoo_create_calendar_event`, `odoo_update_calendar_event`, `odoo_archive_calendar_event` | those three tools answer "module not installed" |
| `project_todo` (To-do app) | `odoo_list_todos`, `odoo_create_todo`, `odoo_update_todo`, `odoo_set_todo_state` | those four tools answer "module not installed" |
| `provider_service_billing` (service register billing) | `odoo_preview_service_billing`, `odoo_create_service_billing_drafts` | those two tools answer "module not installed" |
| `account_invoice_reminder` (OCA) | reminder level/date columns in `odoo_overdue_invoices` and `odoo_customer_statement` | the columns are left out |
| `odoo_mcp_gateway` (this repo, `addons/`) | act-as-caller: every call runs as the OAuth user, with that user's Odoo rights | run with `ODOO_<NAME>_IMPERSONATE` unset; all calls use the service account's rights |

Tools are always listed to the client — MCP tool discovery happens before any
Odoo call — so an assistant may offer an expense tool on an instance that
cannot serve it. The refusal is immediate and explains which module is missing.

## License

LGPL-3
