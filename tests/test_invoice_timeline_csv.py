"""Agency-mode slice #42: CSV export for the invoice detail timeline.

Slices #32–#41 put CSV exports on every CLI list view, every agency
view, and the dashboard index and invoice detail record — but the
detail page's timeline itself, the one chronological record of the
invoice's life (contract acknowledgment, sent, payments, dunning
stages, paid), was still HTML-only: the events had to be retyped
from the page. This slice adds `GET /invoices/{id}/timeline.csv` —
one row per timeline event, in the same order the page prints them,
through one shared library call, plus a Download CSV link on the
detail page's Timeline card. The route is token-gated exactly like
the detail page. Read-only.
"""

from __future__ import annotations

import csv
import io
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from invoiceguard.reports import (
    INVOICE_TIMELINE_CSV_COLUMNS,
    invoice_timeline_csv,
)
from invoiceguard.web import db as wdb
from invoiceguard.web.main import app


def _invoice(db, project, cents, status, currency="USD",
             due_date="2026-12-01"):
    return db.add_invoice(project["id"], "final", cents, currency,
                          status=status, due_date=due_date)


def _set_dates(db, iid, sent_at=None):
    conn = sqlite3.connect(os.environ["INVOICEGUARD_DB"])
    if sent_at is not None:
        conn.execute("UPDATE invoices SET sent_at = ? WHERE id = ?",
                     (sent_at, iid))
    conn.commit()
    conn.close()


def _ack_project(db, project):
    conn = sqlite3.connect(os.environ["INVOICEGUARD_DB"])
    conn.execute(
        "UPDATE projects SET contract_ack = 1, "
        "contract_ack_at = '2026-09-15T10:00:00+00:00' WHERE id = ?",
        (project["id"],))
    conn.commit()
    conn.close()


def _dunning_event(db, iid, stage, sent_at):
    conn = sqlite3.connect(os.environ["INVOICEGUARD_DB"])
    conn.execute(
        "INSERT INTO dunning_events(invoice_id, stage, sent_at) "
        "VALUES (?,?,?)", (iid, stage, sent_at))
    conn.commit()
    conn.close()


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


def _full_timeline_invoice(db, sample_project):
    """Invoice with every timeline kind: ack → sent → bank payment →
    day1 → day7 → manual payment → paid."""
    _ack_project(db, sample_project)
    iid = _invoice(db, sample_project, 50_000, "overdue",
                   due_date="2026-10-07")
    _set_dates(db, iid, sent_at="2026-10-01T09:00:00+00:00")
    db.record_payment(iid, 20_000, method="bank",
                      paid_at="2026-10-05T09:00:00+00:00")
    _dunning_event(db, iid, "day1", "2026-10-08T09:00:00+00:00")
    _dunning_event(db, iid, "day7", "2026-10-14T09:00:00+00:00")
    db.record_payment(iid, 30_000, method="manual",
                      paid_at="2026-10-20T09:00:00+00:00")
    return iid


def test_csv_header_and_full_timeline_in_page_order(tc, db,
                                                    sample_project):
    iid = _full_timeline_invoice(db, sample_project)
    res = tc.get(f"/invoices/{iid}/timeline.csv")
    assert ("invoiceguard-invoice-%d-timeline.csv" % iid
            in res.headers["content-disposition"])
    rows = _csv_rows(res)
    assert rows[0] == INVOICE_TIMELINE_CSV_COLUMNS
    # Same events, same chronological order, as the detail page prints.
    assert rows[1:] == [
        [str(iid), "2026-09-15", "Contract acknowledged", "", "", "", ""],
        [str(iid), "2026-10-01", "Invoice sent", "", "", "", ""],
        [str(iid), "2026-10-05", "Payment received", "200.00", "USD",
         "bank", ""],
        [str(iid), "2026-10-08", "Escalation", "", "", "", "Day 1"],
        [str(iid), "2026-10-14", "Escalation", "", "", "", "Day 7"],
        [str(iid), "2026-10-20", "Payment received", "300.00", "USD",
         "", ""],  # manual: method cell empty, like the page omitting it
        [str(iid), "2026-10-20", "Paid", "", "", "", ""],
    ]


def test_csv_empty_timeline_is_header_only(tc, db, sample_project):
    iid = _invoice(db, sample_project, 50_000, "draft")
    rows = _csv_rows(tc.get(f"/invoices/{iid}/timeline.csv"))
    assert rows == [INVOICE_TIMELINE_CSV_COLUMNS]


def test_csv_unknown_invoice_404(tc):
    res = tc.get("/invoices/999999/timeline.csv")
    assert res.status_code == 404


def test_csv_token_auth(tc, db, sample_project, monkeypatch):
    iid = _invoice(db, sample_project, 50_000, "sent")
    monkeypatch.setenv("INVOICEGUARD_DASHBOARD_TOKEN", "tok-secret")
    assert tc.get(f"/invoices/{iid}/timeline.csv").status_code == 401
    res = tc.get(f"/invoices/{iid}/timeline.csv",
                 headers={"Authorization": "Bearer tok-secret"})
    assert res.status_code == 200
    assert tc.get(f"/invoices/{iid}/timeline.csv",
                  headers={"Authorization": "Bearer wrong"}).status_code == 401
    res = tc.get(f"/invoices/{iid}/timeline.csv?token=tok-secret")
    assert res.status_code == 200
    # The ?token= visit sets the cookie, so the next plain visit works.
    assert tc.get(f"/invoices/{iid}/timeline.csv").status_code == 200


def test_timeline_download_link_on_detail_page(tc, db, sample_project):
    iid = _invoice(db, sample_project, 50_000, "sent")
    res = tc.get(f"/invoices/{iid}")
    assert res.status_code == 200, res.text
    assert f'href="/invoices/{iid}/timeline.csv"' in res.text


def test_csv_formula_injection_neutralized(tc, db, sample_project):
    iid = _invoice(db, sample_project, 50_000, "sent")
    db.record_payment(iid, 10_000, method="=2+5",
                      paid_at="2026-10-05T09:00:00+00:00")
    rows = _csv_rows(tc.get(f"/invoices/{iid}/timeline.csv"))
    assert rows[1][5] == "'=2+5"


def test_library_call_bare_and_hand_built(db, sample_project):
    iid = _full_timeline_invoice(db, sample_project)
    inv = wdb.get_invoice(iid)
    timeline = wdb.build_timeline(
        inv, wdb.dunning_events(iid), wdb.payments(iid))
    parsed = list(csv.reader(io.StringIO(
        invoice_timeline_csv(inv, timeline))))
    assert parsed[0] == INVOICE_TIMELINE_CSV_COLUMNS
    assert len(parsed) == 8  # header + 7 events
    assert parsed[3][2] == "Payment received"
    assert parsed[3][3] == "200.00"
    assert parsed[4][6] == "Day 1"
    # A hand-built timeline (kind fields only) works the same way.
    bare = invoice_timeline_csv(inv, [
        {"kind": "sent", "at": "2026-10-01T09:00:00+00:00"},
        {"kind": "payment", "at": "2026-10-05T09:00:00+00:00",
         "amount_cents": 20_000, "method": "stripe"},
        {"kind": "dunning", "at": "2026-10-08T09:00:00+00:00",
         "stage": "day15"},
    ])
    parsed = list(csv.reader(io.StringIO(bare)))
    assert parsed[1:] == [
        [str(iid), "2026-10-01", "Invoice sent", "", "", "", ""],
        [str(iid), "2026-10-05", "Payment received", "200.00", "USD",
         "stripe", ""],
        [str(iid), "2026-10-08", "Escalation", "", "", "", "Day 15"],
    ]
    # An empty timeline is a header-only CSV.
    assert (list(csv.reader(io.StringIO(
        invoice_timeline_csv(inv, []))))
        == [INVOICE_TIMELINE_CSV_COLUMNS])
