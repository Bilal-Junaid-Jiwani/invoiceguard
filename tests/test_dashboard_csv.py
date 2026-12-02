"""Agency-mode slice #40: CSV export for the dashboard index.

Slices #32–#39 put CSV exports on every CLI list view and payout
timing on every CLI view — but the dashboard index itself, the one
whole-book view an agency operator opens in the browser, was still
HTML-only: the invoice rows had to be retyped from the page. This
slice adds `GET /invoices.csv` — the same invoice list the index
page shows (newest first, same `?status=` filter, same `?as_of=`
projection) as a spreadsheet through one shared library call, with
the same per-invoice payout timing in trailing `payout_status` /
`payout_date` columns, taken from the same `agency summary` rows
the page's Payouts section uses — plus a Download CSV link on the
index page that carries the filter and projection on screen. The
route is token-gated exactly like the index page. Read-only.
"""

from __future__ import annotations

import csv
import io
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from invoiceguard.reports import (
    DASHBOARD_INVOICES_CSV_COLUMNS,
    agency_summary,
    dashboard_invoices_csv,
)
from invoiceguard.web.db import days_overdue


def _invoice(db, project, cents, status, freelancer_id=None,
             currency="USD", due_date="2026-12-01"):
    iid = db.add_invoice(project["id"], "final", cents, currency,
                         status=status, due_date=due_date)
    if freelancer_id is not None:
        db.assign_invoice_freelancer(iid, freelancer_id)
    return iid


def _split_freelancer(db, project, name="Ali R.", split_pct=70.0,
                      paid_cents=90_000, payout_cents=0,
                      cadence="weekly", day=3):
    """Freelancer with one attributed invoice, `paid_cents` collected,
    `payout_cents` already paid out, and a payout schedule."""
    fid = db.add_freelancer(name, split_pct=split_pct,
                            payout_cadence=cadence, payout_day=day)
    iid = _invoice(db, project, 100_000, "sent", fid)
    db.record_payment(iid, paid_cents, method="bank")
    if payout_cents:
        db.record_payout(fid, payout_cents, "USD")
    return fid, iid


@pytest.fixture()
def tc(db):
    """TestClient for the dashboard, seeded through the core DB."""
    from invoiceguard.web import db as wdb
    from invoiceguard.web.main import app
    wdb.init_db()  # web tables (dunning_events, ...) on the same DB
    with TestClient(app) as client:
        yield client


def _csv_rows(res):
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/csv")
    assert "invoiceguard-invoices.csv" in res.headers["content-disposition"]
    return list(csv.reader(io.StringIO(res.text)))


def _by_id(rows):
    return {int(r[0]): r for r in rows[1:]}


def test_csv_header_and_columns_match_index(tc, db, sample_project):
    fid, iid = _split_freelancer(db, sample_project)
    # Explicit as-of: weekly Wednesday, 2026-10-28 is a Wednesday.
    rows = _csv_rows(tc.get("/invoices.csv?as_of=2026-10-28"))
    assert rows[0] == DASHBOARD_INVOICES_CSV_COLUMNS
    by_id = _by_id(rows)
    row = by_id[iid]
    # Same columns the index page prints: client, project, kind,
    # status, amount, paid, outstanding, freelancer, due date.
    assert row[1] == "Acme Corp"
    assert row[2] == "Website redesign"
    assert row[3] == "final"
    assert row[4] == "partially-paid"  # 900 of 1000 collected
    assert row[5] == "1000.00"
    assert row[6] == "USD"
    assert row[7] == "900.00"   # paid
    assert row[8] == "100.00"   # outstanding
    assert row[9] == "Ali R."
    assert row[10] == "2026-12-01"
    # Days overdue is as of today, not the ?as_of= projection — computed
    # through the same helper the page uses, so the test stays green
    # past the due date instead of freezing yesterday's "0".
    assert row[11] == str(days_overdue("2026-12-01", "partially-paid"))
    assert row[12] == ""        # no dunning stage yet
    assert row[13] == "due"     # pay day as of the projection
    assert row[14] == "2026-10-28"


def test_csv_newest_first_and_partial_payment(tc, db, sample_project):
    first = _invoice(db, sample_project, 50_000, "sent")
    second = _invoice(db, sample_project, 75_000, "sent",
                      due_date="2026-11-01")
    db.record_payment(second, 75_000, method="bank")  # flips to paid
    rows = _csv_rows(tc.get("/invoices.csv"))
    ids = [int(r[0]) for r in rows[1:]]
    assert ids == sorted(ids, reverse=True)
    by_id = _by_id(rows)
    assert by_id[second][7] == "750.00"
    assert by_id[second][8] == "0.00"
    assert by_id[first][7] == "0.00"
    assert by_id[first][8] == "500.00"


def test_csv_overdue_days_and_escalation_stage(tc, db, sample_project):
    iid = _invoice(db, sample_project, 50_000, "overdue",
                   due_date="2026-10-07")
    conn = sqlite3.connect(os.environ["INVOICEGUARD_DB"])
    conn.execute(
        "INSERT INTO dunning_events(invoice_id, stage, sent_at) "
        "VALUES (?,?,?)", (iid, "day7", "2026-10-08T09:00:00+00:00"))
    conn.commit()
    conn.close()
    rows = _csv_rows(tc.get("/invoices.csv"))
    row = _by_id(rows)[iid]
    assert row[11] == str(days_overdue("2026-10-07", "overdue"))
    assert row[12] == "Day 7"


def test_csv_status_filter(tc, db, sample_project):
    sent = _invoice(db, sample_project, 50_000, "sent")
    _invoice(db, sample_project, 75_000, "paid")
    rows = _csv_rows(tc.get("/invoices.csv?status=sent"))
    assert [int(r[0]) for r in rows[1:]] == [sent]
    assert all(r[4] == "sent" for r in rows[1:])


def test_csv_unknown_status_404(tc):
    res = tc.get("/invoices.csv?status=nope")
    assert res.status_code == 404


def test_csv_invalid_as_of_400(tc):
    res = tc.get("/invoices.csv?as_of=not-a-date")
    assert res.status_code == 400


def test_csv_empty_book_header_only(tc):
    rows = _csv_rows(tc.get("/invoices.csv"))
    assert rows == [DASHBOARD_INVOICES_CSV_COLUMNS]


# 2026-10-28 is a Wednesday (ISO weekday 3).

def test_csv_due_timing(tc, db, sample_project):
    fid, iid = _split_freelancer(db, sample_project)  # weekly Wed
    rows = _csv_rows(tc.get("/invoices.csv?as_of=2026-10-28"))
    row = _by_id(rows)[iid]
    assert row[13] == "due"
    assert row[14] == "2026-10-28"


def test_csv_overdue_timing(tc, db, sample_project):
    # Monthly day 15, as of 2026-10-31: missed Oct 15, next Nov 15.
    fid, iid = _split_freelancer(db, sample_project, cadence="monthly",
                                 day=15)
    rows = _csv_rows(tc.get("/invoices.csv?as_of=2026-10-31"))
    row = _by_id(rows)[iid]
    assert row[13] == "overdue"
    assert row[14] == "2026-10-15"


def test_csv_unassigned_invoice_empty_timing(tc, db, sample_project):
    _split_freelancer(db, sample_project)  # scheduled freelancer exists
    iid = _invoice(db, sample_project, 50_000, "sent")
    rows = _csv_rows(tc.get("/invoices.csv?as_of=2026-10-28"))
    row = _by_id(rows)[iid]
    assert row[9] == ""
    assert row[13] == ""
    assert row[14] == ""


def test_csv_formula_injection_neutralized(tc, db, sample_project):
    bad = db.add_client("=2+5", "evil@example.test")
    from invoiceguard.contracts import render_contract
    pid = db.add_project(
        bad, "=cmd|calc", 10_000, "USD", 50.0, 1.5, 15,
        render_contract("=2+5", "evil@example.test",
                        "=cmd|calc", 10_000, "USD", 50.0, 1.5, 15))
    db.add_invoice(pid, "final", 10_000, "USD", status="sent",
                   due_date="2026-12-01")
    rows = _csv_rows(tc.get("/invoices.csv"))
    assert any(r[1] == "'=2+5" for r in rows[1:])
    assert any(r[2] == "'=cmd|calc" for r in rows[1:])


def test_csv_token_auth(tc, db, sample_project, monkeypatch):
    _invoice(db, sample_project, 50_000, "sent")
    monkeypatch.setenv("INVOICEGUARD_DASHBOARD_TOKEN", "tok-secret")
    assert tc.get("/invoices.csv").status_code == 401
    res = tc.get("/invoices.csv",
                 headers={"Authorization": "Bearer tok-secret"})
    assert res.status_code == 200
    assert tc.get("/invoices.csv",
                  headers={"Authorization": "Bearer wrong"}).status_code == 401
    res = tc.get("/invoices.csv?token=tok-secret")
    assert res.status_code == 200
    # The ?token= visit sets the cookie, so the next plain visit works.
    assert tc.get("/invoices.csv").status_code == 200


def test_index_download_link_carries_filter_and_projection(
        tc, db, sample_project):
    _invoice(db, sample_project, 50_000, "sent")
    res = tc.get("/?status=sent&as_of=2026-10-28")
    assert res.status_code == 200, res.text
    # Jinja autoescapes the & in the variable-built URL to &amp;.
    assert ('href="/invoices.csv?status=sent&amp;as_of=2026-10-28"'
            in res.text)
    res = tc.get("/")
    assert 'href="/invoices.csv"' in res.text


def test_library_call_with_and_without_timing(db, sample_project):
    from invoiceguard.web import db as wdb
    fid, iid = _split_freelancer(db, sample_project)
    rows = wdb.list_invoices()
    assert len(rows) == 1
    bare = dashboard_invoices_csv(rows)
    parsed = list(csv.reader(io.StringIO(bare)))
    assert parsed[0] == DASHBOARD_INVOICES_CSV_COLUMNS
    assert parsed[1][13] == "" and parsed[1][14] == ""
    timing = {(r["freelancer_id"], r["currency"]): r
              for r in agency_summary(db, as_of="2026-10-28")
              if r["currency"]}
    timed = dashboard_invoices_csv(rows, timing)
    parsed = list(csv.reader(io.StringIO(timed)))
    assert parsed[1][13] == "due"
    assert parsed[1][14] == "2026-10-28"
