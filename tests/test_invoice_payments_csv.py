"""Agency-mode slice #43: CSV export for the invoice detail payments
ledger.

Slices #32–#42 put CSV exports on every CLI list view, every agency
view, and the dashboard index, invoice detail record, and timeline —
but the detail page's payments ledger itself, the one table that
shows every recorded payment with its date, amount, method, and
note, was still HTML-only: the payments had to be retyped from the
page. This slice adds `GET /invoices/{id}/payments.csv` — one row
per recorded payment in the same oldest-first order the page prints
them, through one shared library call, plus a Download CSV link on
the detail page's Payments card. The route is token-gated exactly
like the detail page. Read-only.
"""

from __future__ import annotations

import csv
import io

import pytest
from fastapi.testclient import TestClient

from invoiceguard.reports import (
    INVOICE_PAYMENTS_CSV_COLUMNS,
    invoice_payments_csv,
)
from invoiceguard.web import db as wdb
from invoiceguard.web.main import app


def _invoice(db, project, cents, status, currency="USD",
             due_date="2026-12-01"):
    return db.add_invoice(project["id"], "final", cents, currency,
                          status=status, due_date=due_date)


@pytest.fixture()
def tc(db):
    """TestClient for the dashboard, seeded through the core DB."""
    wdb.init_db()  # web tables (dunning_events, ...) on the same DB
    with TestClient(app) as client:
        yield client


def _csv_rows(res):
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/csv")
    return list(csv.reader(io.StringIO(res.text)))


def _paid_invoice(db, sample_project):
    """Invoice with three payments in page order: bank partial, then
    a manual partial with a note, then the Stripe remainder."""
    iid = _invoice(db, sample_project, 50_000, "partially-paid",
                   due_date="2026-10-07")
    db.record_payment(iid, 20_000, method="bank", note="first instalment",
                      paid_at="2026-10-05T09:00:00+00:00")
    db.record_payment(iid, 10_000, method="manual",
                      paid_at="2026-10-12T09:00:00+00:00")
    db.record_payment(iid, 20_000, method="stripe", note="final",
                      paid_at="2026-10-20T09:00:00+00:00")
    return iid


def test_csv_header_and_payments_in_page_order(tc, db, sample_project):
    iid = _paid_invoice(db, sample_project)
    res = tc.get(f"/invoices/{iid}/payments.csv")
    assert ("invoiceguard-invoice-%d-payments.csv" % iid
            in res.headers["content-disposition"])
    rows = _csv_rows(res)
    assert rows[0] == INVOICE_PAYMENTS_CSV_COLUMNS
    # Same payments, same oldest-first order, as the detail page prints.
    assert rows[1:] == [
        [str(iid), "2026-10-05", "200.00", "USD", "bank",
         "first instalment"],
        [str(iid), "2026-10-12", "100.00", "USD", "manual", ""],
        [str(iid), "2026-10-20", "200.00", "USD", "stripe", "final"],
    ]


def test_csv_empty_ledger_is_header_only(tc, db, sample_project):
    iid = _invoice(db, sample_project, 50_000, "draft")
    rows = _csv_rows(tc.get(f"/invoices/{iid}/payments.csv"))
    assert rows == [INVOICE_PAYMENTS_CSV_COLUMNS]


def test_csv_unknown_invoice_404(tc):
    res = tc.get("/invoices/999999/payments.csv")
    assert res.status_code == 404


def test_csv_token_auth(tc, db, sample_project, monkeypatch):
    iid = _invoice(db, sample_project, 50_000, "sent")
    monkeypatch.setenv("INVOICEGUARD_DASHBOARD_TOKEN", "tok-secret")
    assert tc.get(f"/invoices/{iid}/payments.csv").status_code == 401
    res = tc.get(f"/invoices/{iid}/payments.csv",
                 headers={"Authorization": "Bearer tok-secret"})
    assert res.status_code == 200
    assert tc.get(f"/invoices/{iid}/payments.csv",
                  headers={"Authorization": "Bearer wrong"}).status_code == 401
    res = tc.get(f"/invoices/{iid}/payments.csv?token=tok-secret")
    assert res.status_code == 200
    # The ?token= visit sets the cookie, so the next plain visit works.
    assert tc.get(f"/invoices/{iid}/payments.csv").status_code == 200


def test_payments_download_link_on_detail_page(tc, db, sample_project):
    iid = _invoice(db, sample_project, 50_000, "sent")
    res = tc.get(f"/invoices/{iid}")
    assert res.status_code == 200, res.text
    assert f'href="/invoices/{iid}/payments.csv"' in res.text


def test_csv_formula_injection_neutralized(tc, db, sample_project):
    iid = _invoice(db, sample_project, 50_000, "partially-paid")
    db.record_payment(iid, 10_000, method="=2+5", note="+cmd",
                      paid_at="2026-10-05T09:00:00+00:00")
    rows = _csv_rows(tc.get(f"/invoices/{iid}/payments.csv"))
    assert rows[1][4] == "'=2+5"
    assert rows[1][5] == "'+cmd"


def test_library_call_bare_and_hand_built(db, sample_project):
    iid = _paid_invoice(db, sample_project)
    inv = wdb.get_invoice(iid)
    parsed = list(csv.reader(io.StringIO(
        invoice_payments_csv(inv, wdb.payments(iid)))))
    assert parsed[0] == INVOICE_PAYMENTS_CSV_COLUMNS
    assert len(parsed) == 4  # header + 3 payments
    assert parsed[1][2] == "200.00"
    assert parsed[2][5] == ""  # manual payment: no note
    # A hand-built payments list (ledger fields only) works the same.
    bare = invoice_payments_csv(inv, [
        {"amount_cents": 15_000, "method": "bank", "note": None,
         "paid_at": "2026-10-05T09:00:00+00:00"},
    ])
    parsed = list(csv.reader(io.StringIO(bare)))
    assert parsed[1:] == [
        [str(iid), "2026-10-05", "150.00", "USD", "bank", ""],
    ]
    # An empty ledger is a header-only CSV.
    assert (list(csv.reader(io.StringIO(
        invoice_payments_csv(inv, []))))
        == [INVOICE_PAYMENTS_CSV_COLUMNS])
