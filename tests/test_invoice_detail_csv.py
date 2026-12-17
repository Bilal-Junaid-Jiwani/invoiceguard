"""Agency-mode slice #41: CSV export for the invoice detail page.

Slices #32–#40 put CSV exports on every CLI list view and payout
timing on every CLI view, and slice #40 put one on the dashboard
index — but the invoice detail page itself, the one view that shows
an invoice's full record (sent and paid-in-full dates, contract
acknowledgment, deposit, late-fee rate and grace, accrued fees,
total with fees, project value), was still HTML-only: the record
had to be retyped from the page. This slice adds
`GET /invoices/{id}.csv` — the same record the detail page shows
as a spreadsheet through one shared library call, with the same
per-invoice payout timing in trailing `payout_status` /
`payout_date` columns, taken from the same `agency summary` rows
the page's Freelancer row uses — plus a Download CSV link on the
detail page that carries the `?as_of=` projection on screen. The
route is token-gated exactly like the detail page. Read-only.
"""

from __future__ import annotations

import csv
import io
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from invoiceguard.late_fees import late_fee_summary
from invoiceguard.reports import (
    INVOICE_DETAIL_CSV_COLUMNS,
    agency_summary,
    invoice_detail_csv,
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


def _set_dates(db, iid, sent_at=None, paid_at=None):
    conn = sqlite3.connect(os.environ["INVOICEGUARD_DB"])
    if sent_at is not None:
        conn.execute("UPDATE invoices SET sent_at = ? WHERE id = ?",
                     (sent_at, iid))
    if paid_at is not None:
        conn.execute("UPDATE invoices SET paid_at = ? WHERE id = ?",
                     (paid_at, iid))
    conn.commit()
    conn.close()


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
    return list(csv.reader(io.StringIO(res.text)))


def test_csv_header_and_columns_match_detail(tc, db, sample_project):
    fid, iid = _split_freelancer(db, sample_project)
    # Explicit as-of: weekly Wednesday, 2026-10-28 is a Wednesday.
    res = tc.get(f"/invoices/{iid}.csv?as_of=2026-10-28")
    assert "invoiceguard-invoice-%d.csv" % iid in res.headers[
        "content-disposition"]
    rows = _csv_rows(res)
    assert rows[0] == INVOICE_DETAIL_CSV_COLUMNS
    assert len(rows) == 2
    row = rows[1]
    # Same facts the detail page prints: client + email, project,
    # kind, status, amounts, freelancer, due date.
    assert row[0] == str(iid)
    assert row[1] == "Acme Corp"
    assert row[2] == "billing@acme.test"
    assert row[3] == "Website redesign"
    assert row[4] == "final"
    assert row[5] == "partially-paid"  # 900 of 1000 collected
    assert row[6] == ""                # not paid late
    assert row[7] == "1000.00"
    assert row[8] == "USD"
    assert row[9] == "900.00"          # paid
    assert row[10] == "100.00"         # outstanding
    assert row[11] == "Ali R."
    assert row[12] == "2026-12-01"
    # Days overdue is as of today — computed through the same helper
    # the page uses, so the test stays green past the due date
    # instead of freezing yesterday's "0".
    assert row[13] == str(days_overdue("2026-12-01", "partially-paid"))
    assert row[14] == ""               # no dunning stage yet
    # Detail-only facts the index CSV does not carry.
    assert row[15] == ""               # never sent
    assert row[16] == ""               # not paid in full
    assert row[17] == "no-ack"         # contract not acknowledged
    assert row[18] == ""               # no ack date
    assert row[19] == "50.0"           # deposit %
    assert row[20] == "1.5"            # late-fee rate %
    assert row[21] == "15"             # grace days
    # Late fees are as of today (the ?as_of= projection moves only
    # the payout timing, exactly like the detail page) — computed
    # through the same calculator the route uses, so the test stays
    # green once accrual starts (2026-12-17 for this due date +
    # grace) and once full months elapse, instead of freezing the
    # pre-accrual zeros.
    late = late_fee_summary(db.invoice_full(iid))
    assert row[22] == f"{late['fees_cents'] / 100:.2f}"
    assert row[23] == str(late["months"])
    assert row[24] == (late["accrual_start"] or "")
    assert row[25] == f"{late['total_cents'] / 100:.2f}"
    assert row[26] == "2000.00"        # project value
    assert row[27] == "USD"
    assert row[28] == "due"            # pay day as of the projection
    assert row[29] == "2026-10-28"


def test_csv_paid_late_and_ack(tc, db, sample_project):
    iid = _invoice(db, sample_project, 50_000, "overdue",
                   due_date="2026-10-07")
    _set_dates(db, iid, sent_at="2026-10-01T09:00:00+00:00")
    conn = sqlite3.connect(os.environ["INVOICEGUARD_DB"])
    conn.execute(
        "UPDATE projects SET contract_ack = 1, "
        "contract_ack_at = '2026-09-15T10:00:00+00:00' WHERE id = ?",
        (sample_project["id"],))
    conn.commit()
    conn.close()
    # Paid in full after the due date: paid late.
    db.record_payment(iid, 50_000, method="bank",
                      paid_at="2026-11-01T09:00:00+00:00")
    rows = _csv_rows(tc.get(f"/invoices/{iid}.csv"))
    row = rows[1]
    assert row[5] == "paid"
    assert row[6] == "late"
    assert row[15] == "2026-10-01"
    assert row[16] == "2026-11-01"
    assert row[17] == "ack"
    assert row[18] == "2026-09-15"
    assert row[10] == "0.00"           # outstanding
    assert row[22] == "0.00"           # no fees: nothing outstanding
    assert row[25] == "0.00"


def test_csv_overdue_days_stage_and_fees(tc, db, sample_project):
    from invoiceguard.web import db as wdb
    iid = _invoice(db, sample_project, 50_000, "overdue",
                   due_date="2026-10-07")
    conn = sqlite3.connect(os.environ["INVOICEGUARD_DB"])
    conn.execute(
        "INSERT INTO dunning_events(invoice_id, stage, sent_at) "
        "VALUES (?,?,?)", (iid, "day7", "2026-10-08T09:00:00+00:00"))
    conn.commit()
    conn.close()
    rows = _csv_rows(tc.get(f"/invoices/{iid}.csv"))
    row = rows[1]
    assert row[13] == str(days_overdue("2026-10-07", "overdue"))
    assert row[14] == "Day 7"
    # Fees agree with the same late-fee summary the page prints.
    late = late_fee_summary(wdb.get_invoice(iid))
    assert late["fees_cents"] > 0
    assert row[22] == "%.2f" % (late["fees_cents"] / 100)
    assert row[23] == str(late["months"])
    assert row[24] == late["accrual_start"]
    assert row[25] == "%.2f" % (late["total_cents"] / 100)
    assert float(row[25]) > float(row[10])


def test_csv_unknown_invoice_404(tc):
    res = tc.get("/invoices/999999.csv")
    assert res.status_code == 404


def test_csv_invalid_as_of_400(tc, db, sample_project):
    iid = _invoice(db, sample_project, 50_000, "sent")
    res = tc.get(f"/invoices/{iid}.csv?as_of=not-a-date")
    assert res.status_code == 400


def test_csv_unassigned_invoice_empty_timing(tc, db, sample_project):
    _split_freelancer(db, sample_project)  # scheduled freelancer exists
    iid = _invoice(db, sample_project, 50_000, "sent")
    rows = _csv_rows(tc.get(f"/invoices/{iid}.csv?as_of=2026-10-28"))
    row = rows[1]
    assert row[11] == ""
    assert row[28] == ""
    assert row[29] == ""


def test_csv_overdue_timing(tc, db, sample_project):
    # Monthly day 15, as of 2026-10-31: missed Oct 15, next Nov 15.
    fid, iid = _split_freelancer(db, sample_project, cadence="monthly",
                                 day=15)
    rows = _csv_rows(tc.get(f"/invoices/{iid}.csv?as_of=2026-10-31"))
    row = rows[1]
    assert row[28] == "overdue"
    assert row[29] == "2026-10-15"


def test_csv_formula_injection_neutralized(tc, db, sample_project):
    bad = db.add_client("=2+5", "evil@example.test")
    from invoiceguard.contracts import render_contract
    pid = db.add_project(
        bad, "=cmd|calc", 10_000, "USD", 50.0, 1.5, 15,
        render_contract("=2+5", "evil@example.test",
                        "=cmd|calc", 10_000, "USD", 50.0, 1.5, 15))
    iid = db.add_invoice(pid, "final", 10_000, "USD", status="sent",
                         due_date="2026-12-01")
    rows = _csv_rows(tc.get(f"/invoices/{iid}.csv"))
    assert rows[1][1] == "'=2+5"
    assert rows[1][3] == "'=cmd|calc"


def test_csv_token_auth(tc, db, sample_project, monkeypatch):
    iid = _invoice(db, sample_project, 50_000, "sent")
    monkeypatch.setenv("INVOICEGUARD_DASHBOARD_TOKEN", "tok-secret")
    assert tc.get(f"/invoices/{iid}.csv").status_code == 401
    res = tc.get(f"/invoices/{iid}.csv",
                 headers={"Authorization": "Bearer tok-secret"})
    assert res.status_code == 200
    assert tc.get(f"/invoices/{iid}.csv",
                  headers={"Authorization": "Bearer wrong"}).status_code == 401
    res = tc.get(f"/invoices/{iid}.csv?token=tok-secret")
    assert res.status_code == 200
    # The ?token= visit sets the cookie, so the next plain visit works.
    assert tc.get(f"/invoices/{iid}.csv").status_code == 200


def test_detail_download_link_carries_projection(tc, db, sample_project):
    iid = _invoice(db, sample_project, 50_000, "sent")
    res = tc.get(f"/invoices/{iid}?as_of=2026-10-28")
    assert res.status_code == 200, res.text
    assert (f'href="/invoices/{iid}.csv?as_of=2026-10-28"'
            in res.text)
    res = tc.get(f"/invoices/{iid}")
    assert f'href="/invoices/{iid}.csv"' in res.text


def test_library_call_with_and_without_timing_and_late(db, sample_project):
    from invoiceguard.web import db as wdb
    fid, iid = _split_freelancer(db, sample_project)
    inv = wdb.get_invoice(iid)
    bare = invoice_detail_csv(inv)
    parsed = list(csv.reader(io.StringIO(bare)))
    assert parsed[0] == INVOICE_DETAIL_CSV_COLUMNS
    assert parsed[1][28] == "" and parsed[1][29] == ""
    assert parsed[1][22] == "0.00"     # no late dict: no fees
    assert parsed[1][25] == parsed[1][10]  # total = outstanding
    late = {"fees_cents": 750, "months": 1,
            "accrual_start": "2026-10-22", "rate_pct": 1.5,
            "total_cents": 10750}
    timed = invoice_detail_csv(
        inv, late,
        {(r["freelancer_id"], r["currency"]): r
         for r in agency_summary(db, as_of="2026-10-28")
         if r["currency"]})
    parsed = list(csv.reader(io.StringIO(timed)))
    assert parsed[1][20] == "1.5"
    assert parsed[1][22] == "7.50"
    assert parsed[1][23] == "1"
    assert parsed[1][24] == "2026-10-22"
    assert parsed[1][25] == "107.50"
    assert parsed[1][28] == "due"
    assert parsed[1][29] == "2026-10-28"
