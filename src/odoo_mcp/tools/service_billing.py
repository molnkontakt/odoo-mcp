"""Recurring customer invoicing from a service register (`provider_service_billing`).

The Odoo addon owns the whole calculation: what each customer owes for a
period, who may see it, and a ledger that stops a charge from being invoiced
twice. These tools only start it and report the outcome. Building the same
invoices with `odoo_create_invoice` would leave the ledger unaware of them, and
the next run would bill the period again.

Why the wizard and not `provider.billing` directly
--------------------------------------------------
`provider.billing.preview()` / `.create_drafts()` return dicts containing
`None`, which Odoo's XML-RPC endpoint refuses to serialise. It fails *after* the
transaction is committed, so a direct `create_drafts` would create the invoices
and then report an error. The wizard (the same one the Odoo UI uses) runs the
same methods, returns a plain action, and keeps the result as JSON text.
"""

from __future__ import annotations

import json
import re
from typing import Any

from odoo_mcp.app import mcp
from odoo_mcp.audit import audit_call
from odoo_mcp.auth import SCOPE_READ, SCOPE_WRITE, requires_scope
from odoo_mcp.client import enter_company_scope, get_client, model_installed
from odoo_mcp.instances import Instance, resolve_instance
from odoo_mcp.validators import ValidationError

WIZARD = "provider.billing.wizard"
_PERIOD = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


def _require_service_billing(client: Any, instance: str) -> None:
    if not model_installed(client, WIZARD):
        raise ValidationError(
            f"The service billing app (module provider_service_billing) is not installed on "
            f"{instance}; the service billing tools are unavailable there."
        )


def _period_date(period: str) -> str:
    if not _PERIOD.fullmatch(period):
        raise ValidationError(f"period must be YYYY-MM, got {period!r}")
    return f"{period}-01"


def _new_wizard(client: Any, period_date: str, partner_ids: list[int]) -> int:
    return int(client.execute_kw(WIZARD, "create", [{
        "period_month": period_date, "partner_ids": [(6, 0, partner_ids)],
    }]))


def _result(client: Any, wizard_id: int) -> dict[str, Any]:
    rows = client.execute_kw(WIZARD, "read", [[wizard_id]], {"fields": ["result_json"]})
    return dict(json.loads(rows[0]["result_json"]))


def _issues(raw: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [{"blocking": bool(i.get("blocking")), "message": i.get("message")} for i in raw or []]


def _invoice(inv: dict[str, Any]) -> dict[str, Any]:
    """The reviewable part of one proposal; internal ids, keys and cost links stay out."""
    existing, move = inv.get("existing") or {}, inv.get("move") or {}
    return {
        "partner_id": inv["partner_id"],
        "partner": inv["partner_name"],
        "status": inv["status"],
        "period": inv.get("period_label"),
        "invoice_date": inv.get("invoice_date"),
        "ref": inv.get("ref"),
        "currency": inv.get("currency"),
        "amount_untaxed": inv.get("amount_untaxed"),
        "amount_tax": inv.get("amount_tax"),
        "amount_total": inv.get("amount_total"),
        "move_id": move.get("id") or existing.get("move_id"),
        "error": inv.get("error"),
        "issues": _issues(inv.get("issues")),
        "lines": [
            {k: line.get(k) for k in ("name", "quantity", "price_unit", "subtotal")}
            for line in inv.get("lines") or []
        ],
    }


def _untaxed(invoices: list[dict[str, Any]]) -> float:
    return round(sum(i["amount_untaxed"] or 0.0 for i in invoices), 2)


@mcp.tool()
@requires_scope(SCOPE_READ)
def odoo_preview_service_billing(
    period: str,
    partner_ids: list[int] | None = None,
    company_id: int | None = None,
    instance: Instance | None = None,
) -> dict[str, Any]:
    """What the service register would invoice for a period. Creates no invoices.

    Use this for recurring customer invoicing (licences, fixed packages,
    domains) when the service billing app is installed. Show the result to the
    user before calling `odoo_create_service_billing_drafts`.

    `status` per customer: "ready" can be created; "blocked" see `issues`;
    "exists" already invoiced (`move_id`); "empty" nothing to invoice;
    "not_due" e.g. a quarterly customer outside quarter end; "script" and
    "before_since" are not (yet) invoiced by Odoo. Provider data that has not
    been synced yet shows up as an issue.

    Args:
        instance: instance name; may be omitted when only one is configured
        period: the month to invoice, YYYY-MM. Quarterly customers are included
            in the last month of the quarter.
        partner_ids: only these customers (default: everyone with something to invoice)
        company_id: the invoicing company; pass it when there are several

    Returns:
        {period, company_id, ready_partner_ids, ready_total_untaxed, issues, invoices}
    """
    period_date = _period_date(period)
    instance = resolve_instance(instance)
    client = get_client(instance)
    _require_service_billing(client, instance)
    enter_company_scope(company_id)
    wizard_id = _new_wizard(client, period_date, [int(p) for p in partner_ids or []])
    client.execute_kw(WIZARD, "action_preview", [[wizard_id]])
    result = _result(client, wizard_id)
    invoices = [_invoice(i) for i in result["invoices"]]
    ready = [i for i in invoices if i["status"] == "ready"]
    return {
        "period": result["period"],
        "company_id": result["company_id"],
        "ready_partner_ids": [i["partner_id"] for i in ready],
        "ready_total_untaxed": _untaxed(ready),
        "issues": _issues(result.get("issues")),
        "invoices": invoices,
    }


@mcp.tool()
@requires_scope(SCOPE_WRITE)
def odoo_create_service_billing_drafts(
    period: str,
    partner_ids: list[int],
    expected_total_untaxed: float,
    company_id: int | None = None,
    instance: Instance | None = None,
) -> dict[str, Any]:
    """Create the DRAFT invoices that `odoo_preview_service_billing` showed.

    Nothing is posted or sent. The preview is run again first, and nothing is
    created unless every listed customer is "ready" and their total still
    equals `expected_total_untaxed`. A period that is already invoiced is
    refused, so after a timeout it is safe to run the preview and look.

    Args:
        instance: instance name; may be omitted when only one is configured
        period: YYYY-MM, as in the preview
        partner_ids: the customers to invoice (required; `ready_partner_ids` or a subset)
        expected_total_untaxed: sum of their `amount_untaxed` in the preview the user reviewed
        company_id: same as in the preview

    Returns:
        {period, company_id, created_count, created_total_untaxed, all_created, invoices}.
        One customer can fail without stopping the others: check `all_created`,
        and `status`/`error` per invoice.
    """
    period_date = _period_date(period)
    wanted = sorted({int(p) for p in partner_ids})
    if not wanted:
        raise ValidationError("partner_ids must not be empty; list the customers to invoice")
    instance = resolve_instance(instance)
    client = get_client(instance)
    _require_service_billing(client, instance)
    enter_company_scope(company_id)
    params = {"period": period, "partner_ids": wanted, "company_id": company_id,
              "expected_total_untaxed": expected_total_untaxed}
    with audit_call(
        tool="odoo_create_service_billing_drafts", instance=instance, params=params
    ) as ctx:
        wizard_id = _new_wizard(client, period_date, wanted)
        client.execute_kw(WIZARD, "action_preview", [[wizard_id]])
        preview = [_invoice(i) for i in _result(client, wizard_id)["invoices"]]
        found = sorted(i["partner_id"] for i in preview)
        if found != wanted:
            raise ValidationError(
                f"The register answered for customers {found}, not {wanted}. Use the partner_id "
                f"values from odoo_preview_service_billing (the company, not a contact). "
                f"Nothing was created."
            )
        not_ready = [f"{i['partner']} ({i['status']})" for i in preview if i["status"] != "ready"]
        if not_ready:
            raise ValidationError(
                f"Not ready to invoice: {', '.join(not_ready)}. Nothing was created."
            )
        total = _untaxed(preview)
        if abs(total - float(expected_total_untaxed)) >= 0.005:
            raise ValidationError(
                f"The total is now {total:.2f}, not the expected {float(expected_total_untaxed):.2f}. "
                f"Preview again and let the user review it. Nothing was created."
            )

        client.execute_kw(WIZARD, "action_create", [[wizard_id]])
        ctx.mark_committed()
        result = _result(client, wizard_id)
        invoices = [_invoice(i) for i in result["invoices"]]
        created = [i for i in invoices if i["status"] == "created"]
        ctx.summary = f"created {len(created)}/{len(wanted)} drafts: {[i['move_id'] for i in created]}"
        return {
            "period": result["period"],
            "company_id": result["company_id"],
            "created_count": len(created),
            "created_total_untaxed": _untaxed(created),
            "all_created": len(created) == len(wanted),
            "invoices": invoices,
        }
