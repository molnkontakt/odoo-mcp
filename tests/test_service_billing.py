"""Service billing: the register decides, and only what was reviewed is created."""

from __future__ import annotations

import json
import xmlrpc.client
from contextlib import contextmanager

import pytest

from odoo_mcp.tools import service_billing as sb
from odoo_mcp.validators import ValidationError

WIZARD = "provider.billing.wizard"


def _inv(partner_id=10, status="ready", untaxed=100.0, **extra):
    return {
        "partner_id": partner_id, "partner_name": f"Customer {partner_id}", "status": status,
        "period_label": "september 2026", "invoice_date": "2026-10-01", "ref": "R", "currency": "SEK",
        "amount_untaxed": untaxed, "amount_tax": untaxed / 4, "amount_total": untaxed * 1.25,
        "existing": None, "move": None, "error": None, "issues": [],
        "lines": [{"name": "Licence", "quantity": 1.0, "price_unit": untaxed, "subtotal": untaxed,
                   "charge_key": "internal", "cost_line_ids": [1, 2]}],
        **extra,
    }


def _payload(*invoices, issues=()):
    return {"period": "2026-09", "company_id": 1, "issues": list(issues), "invoices": list(invoices)}


@pytest.fixture
def odoo(mock_client, monkeypatch):
    """`odoo.preview` / `odoo.created`: what the wizard stores after each button."""
    monkeypatch.setattr(sb, "get_client", lambda inst: mock_client)
    monkeypatch.setattr(sb, "resolve_instance", lambda inst: inst or "dev")
    mock_client.preview = _payload(_inv())
    mock_client.created = _payload(_inv(status="created", move={"id": 900, "name": "/"}))
    stored = {}

    def press(name):
        def handler(args, kwargs):
            stored["json"] = json.dumps(getattr(mock_client, name))
            return {"type": "ir.actions.act_window"}
        return handler

    mock_client.state = {WIZARD: {
        "fields_get": {"id": {"type": "integer"}}, "create": 5,
        "action_preview": press("preview"), "action_create": press("created"),
        "read": lambda args, kwargs: [{"id": 5, "result_json": stored["json"]}],
    }}
    return mock_client


@pytest.fixture
def audit(monkeypatch):
    class Ctx:
        summary = None
        committed = False

        def mark_committed(self):
            self.committed = True

    seen = Ctx()

    @contextmanager
    def fake(**kwargs):
        seen.kwargs = kwargs
        yield seen

    monkeypatch.setattr(sb, "audit_call", fake)
    return seen


def _methods(client):
    return [method for _model, method, _args, _kwargs in client.calls]


def _create(**overrides):
    return sb.odoo_create_service_billing_drafts(
        **{"period": "2026-09", "partner_ids": [10], "expected_total_untaxed": 100.0, "instance": "dev", **overrides})


class TestPreview:
    def test_creates_nothing_and_totals_only_the_ready_ones(self, odoo):
        odoo.preview = _payload(
            _inv(10), _inv(11, untaxed=50.55), _inv(12, status="exists", untaxed=70.0, existing={"move_id": 77}),
            issues=[{"code": "x", "blocking": False, "message": "2 cost lines lack a customer"}])
        result = sb.odoo_preview_service_billing("2026-09", instance="dev")
        assert "action_create" not in _methods(odoo)
        assert result["ready_partner_ids"] == [10, 11]
        assert result["ready_total_untaxed"] == 150.55
        assert result["invoices"][2]["move_id"] == 77
        assert result["issues"] == [{"blocking": False, "message": "2 cost lines lack a customer"}]

    def test_passes_the_period_and_customers(self, odoo):
        sb.odoo_preview_service_billing("2026-09", partner_ids=[10], instance="dev")
        create = next(c for c in odoo.calls if c[1] == "create")
        assert create[2] == [{"period_month": "2026-09-01", "partner_ids": [(6, 0, [10])]}]

    def test_internal_keys_stay_out(self, odoo):
        result = sb.odoo_preview_service_billing("2026-09", instance="dev")
        assert set(result["invoices"][0]["lines"][0]) == {"name", "quantity", "price_unit", "subtotal"}

    @pytest.mark.parametrize("period", ["2026-13", "2026-9", "2026-09-01", "september", "2026-09\n"])
    def test_bad_period_never_reaches_odoo(self, odoo, period):
        with pytest.raises(ValidationError, match="YYYY-MM"):
            sb.odoo_preview_service_billing(period, instance="dev")
        assert odoo.calls == []


class TestCreate:
    def test_creates_what_was_reviewed(self, odoo, audit):
        result = _create()
        methods = _methods(odoo)
        assert methods.index("action_preview") < methods.index("action_create")
        assert result["all_created"] and result["created_count"] == 1
        assert result["created_total_untaxed"] == 100.0
        assert result["invoices"][0]["move_id"] == 900
        assert audit.committed and "900" in audit.summary
        assert audit.kwargs["params"]["partner_ids"] == [10]

    @pytest.mark.parametrize("status", ["blocked", "exists", "script", "before_since", "not_due", "empty"])
    def test_one_customer_that_is_not_ready_stops_all(self, odoo, audit, status):
        odoo.preview = _payload(_inv(10), _inv(11, status=status, untaxed=0.0))
        with pytest.raises(ValidationError, match=f"Customer 11 \\({status}\\)"):
            _create(partner_ids=[10, 11])
        assert "action_create" not in _methods(odoo)

    @pytest.mark.parametrize("expected", [99.99, 100.01, 0.0])
    def test_changed_total_stops_it(self, odoo, audit, expected):
        with pytest.raises(ValidationError, match="total is now 100.00"):
            _create(expected_total_untaxed=expected)
        assert "action_create" not in _methods(odoo)

    def test_contact_resolved_to_another_customer_stops_it(self, odoo, audit):
        with pytest.raises(ValidationError, match="not a contact"):
            _create(partner_ids=[999])
        assert "action_create" not in _methods(odoo)

    def test_empty_customer_list_is_refused(self, odoo, audit):
        """An empty list means *everyone* to the wizard."""
        with pytest.raises(ValidationError, match="must not be empty"):
            _create(partner_ids=[])
        assert odoo.calls == []

    def test_partial_failure_is_reported(self, odoo, audit):
        odoo.preview = _payload(_inv(10), _inv(11))
        odoo.created = _payload(_inv(10, status="created", move={"id": 900}),
                                _inv(11, status="failed", error="No journal"))
        result = _create(partner_ids=[11, 10, 10], expected_total_untaxed=200)
        assert not result["all_created"] and result["created_count"] == 1
        assert result["created_total_untaxed"] == 100.0
        assert result["invoices"][1]["error"] == "No journal"

    def test_failure_after_creation_counts_as_committed(self, odoo, audit):
        odoo.created = {"unexpected": True}
        with pytest.raises(KeyError):
            _create()
        assert audit.committed


def test_missing_module_is_explained(odoo, audit):
    def missing(args, kwargs):
        raise xmlrpc.client.Fault(2, f"Object {WIZARD} doesn't exist")

    odoo.state[WIZARD]["fields_get"] = missing
    for call in (lambda: sb.odoo_preview_service_billing("2026-09", instance="dev"), _create):
        with pytest.raises(ValidationError, match="not installed on dev"):
            call()
    assert set(_methods(odoo)) == {"fields_get"}
