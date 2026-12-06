"""Agency-mode slice #46: CSV export for the dashboard Payouts section.

Slices #40 and #46–#49 put CSV exports on the dashboard index, the
invoice detail page, its timeline, and its payments ledger — but the
index page's Payouts section itself, the one whole-book view of who
needs paying now, was still HTML-only: the per-freelancer timing had
to be retyped from the page. This slice adds `GET /payouts.csv` — the
same per-freelancer rollup the section prints (one row per roster
freelancer with a timing entry, in roster order) as a spreadsheet
through one shared library call, with the page's timing phrase split
into machine-usable columns (status, currency count, missed/next
date), projected with the same `?as_of=`, plus a Download CSV link
in the section header that carries the projection on screen. The
route is token-gated exactly like the index page. Read-only.
"""

from __future__ import annotations

import csv
import io
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from invoiceguard.contracts import render_contract
from invoiceguard.db import DB
from invoiceguard.reports import (
    DASHBOARD_PAYOUTS_CSV_COLUMNS,
    dashboard_payouts_csv,
)

TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)
IN_TWO_DAYS = TODAY + timedelta(days=2)
TEN_DAYS_AGO = TODAY - timedelta(days=10)

DASH_TOKEN = "payouts-csv-test-token"


def _invoice(db, project, cents, status, freelancer_id=None,
             currency="USD"):
    iid = db.add_invoice(project["id"], "final", cents, currency,
                         status=status, due_date="2026-01-01")
    if freelancer_id is not None:
        db.assign_invoice_freelancer(iid, freelancer_id)
    return iid


def _paid_freelancer(db, project, name, split_pct=70.0,
                     paid_cents=90_000, payout_cents=10_000,
                     payout_at=None, cadence="weekly", day=None,
                     currency="USD"):
    """Freelancer with one attributed invoice, `paid_cents` collected
    and `payout_cents` already paid out (on `payout_at`), with a
    payout schedule. `day` is the ISO weekday for weekly schedules.
    """
    fid = db.add_freelancer(name, split_pct=split_pct,
                            payout_cadence=cadence, payout_day=day)
    iid = _invoice(db, project, 100_000, "sent", fid, currency)
    db.record_payment(iid, paid_cents, method="bank")
    if payout_cents:
        db.record_payout(fid, payout_cents, currency,
                         paid_at=payout_at or TEN_DAYS_AGO.isoformat())
    return fid


@pytest.fixture()
def tc(db):
    """TestClient for the dashboard, seeded through the core DB."""
    from invoiceguard.web import db as wdb
    from invoiceguard.web.main import app
    wdb.init_db()  # web tables (dunning_events, ...) on the same DB
    with TestClient(app) as client:
        yield client


@pytest.fixture()
def authed_tc(tmp_path, monkeypatch):
    """TestClient with a dashboard token configured via env."""
    db_path = str(tmp_path / "web.db")
    monkeypatch.setenv("INVOICEGUARD_DB", db_path)
    monkeypatch.setenv("INVOICEGUARD_DASHBOARD_TOKEN", DASH_TOKEN)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("INVOICEGUARD_CONFIG", str(cfg_dir / "config.yaml"))
    d = DB(db_path)
    cid = d.add_client("Acme Corp", "billing@acme.test")
    contract = render_contract("Acme Corp", "billing@acme.test",
                               "Website redesign", 200_000, "USD",
                               50.0, 1.5, 15)
    pid = d.add_project(cid, "Website redesign", 200_000, "USD",
                        50.0, 1.5, 15, contract)
    _paid_freelancer(d, d.get_project(pid), "Due Dana",
                     day=TODAY.isoweekday())
    d.close()
    from invoiceguard.web import db as wdb
    from invoiceguard.web.main import app
    wdb.init_db()
    with TestClient(app) as client:
        yield client


def _csv_rows(res):
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/csv")
    assert "invoiceguard-payouts.csv" in res.headers["content-disposition"]
    return list(csv.reader(io.StringIO(res.text)))


def _by_name(rows):
    return {r[0]: r for r in rows[1:]}


def test_csv_header_and_columns_match_payouts_section(tc, db,
                                                      sample_project):
    _paid_freelancer(db, sample_project, "Due Dana",
                     day=TODAY.isoweekday())
    rows = _csv_rows(tc.get("/payouts.csv"))
    assert rows[0] == DASHBOARD_PAYOUTS_CSV_COLUMNS
    row = _by_name(rows)["Due Dana"]
    # Same facts the Payouts section prints: the freelancer, the
    # rollup status, the currency count, and the next payout date —
    # the page's "payout due (next payout <today>)" phrase split
    # into columns.
    assert row[1] == "due"
    assert row[2] == "1"
    assert row[3] == TODAY.isoformat()


def test_csv_overdue_carries_missed_date(tc, db, sample_project):
    # Most recent run was yesterday; the recorded payout (10 days
    # ago) predates it, so the run is still owed.
    _paid_freelancer(db, sample_project, "Overdue Omar",
                     day=YESTERDAY.isoweekday())
    rows = _csv_rows(tc.get("/payouts.csv"))
    row = _by_name(rows)["Overdue Omar"]
    assert row[1] == "overdue"
    assert row[2] == "1"
    assert row[3] == YESTERDAY.isoformat()


def test_csv_upcoming_carries_next_date(tc, db, sample_project):
    # Next run in two days; the most recent run (five days ago) was
    # cleared by a payout recorded yesterday.
    _paid_freelancer(db, sample_project, "Upcoming Uma",
                     day=IN_TWO_DAYS.isoweekday(),
                     payout_at=YESTERDAY.isoformat())
    rows = _csv_rows(tc.get("/payouts.csv"))
    row = _by_name(rows)["Upcoming Uma"]
    assert row[1] == "upcoming"
    assert row[2] == "1"
    assert row[3] == IN_TWO_DAYS.isoformat()


def test_csv_settled_and_no_schedule_carry_empty_date(tc, db,
                                                      sample_project):
    # 70% of 90,000 collected is 63,000 — paid in full, so the share
    # is settled even though the next run is still ahead.
    _paid_freelancer(db, sample_project, "Settled Sara",
                     paid_cents=90_000, payout_cents=63_000,
                     day=IN_TWO_DAYS.isoweekday())
    fid = db.add_freelancer("No Sched", split_pct=70.0)
    iid = _invoice(db, sample_project, 100_000, "sent", fid)
    db.record_payment(iid, 90_000, method="bank")
    db.record_payout(fid, 10_000, "USD", paid_at="2026-10-20")
    rows = _csv_rows(tc.get("/payouts.csv"))
    by_name = _by_name(rows)
    assert by_name["Settled Sara"][1:] == ["settled", "1", ""]
    assert by_name["No Sched"][1:] == ["no schedule", "1", ""]


def test_csv_multi_currency_rollup(tc, db, sample_project):
    # Overdue in both USD and EUR: one row, currency count 2, the
    # earliest missed run.
    fid = db.add_freelancer("Multi Mina", split_pct=70.0,
                            payout_cadence="weekly",
                            payout_day=YESTERDAY.isoweekday())
    for currency in ("USD", "EUR"):
        iid = _invoice(db, sample_project, 100_000, "sent", fid,
                       currency)
        db.record_payment(iid, 90_000, method="bank")
        db.record_payout(fid, 10_000, currency,
                         paid_at=TEN_DAYS_AGO.isoformat())
    rows = _csv_rows(tc.get("/payouts.csv"))
    assert _by_name(rows)["Multi Mina"][1:] == [
        "overdue", "2", YESTERDAY.isoformat()]


def test_csv_as_of_projection(tc, db, sample_project):
    # Weekly Wednesday: as of Wednesday 2026-10-28 the run is due
    # today; as of the Thursday after, the run is missed. The payout
    # is recorded 2026-10-20 — before the 2026-10-21 run — so it
    # clears neither projection's run.
    _paid_freelancer(db, sample_project, "Due Dana", day=3,
                     payout_at="2026-10-20")
    rows = _csv_rows(tc.get("/payouts.csv?as_of=2026-10-28"))
    assert _by_name(rows)["Due Dana"][1:] == ["due", "1", "2026-10-28"]
    rows = _csv_rows(tc.get("/payouts.csv?as_of=2026-10-29"))
    assert _by_name(rows)["Due Dana"][1:] == [
        "overdue", "1", "2026-10-28"]


def test_csv_invalid_as_of_400(tc, db, sample_project):
    r = tc.get("/payouts.csv?as_of=not-a-date")
    assert r.status_code == 400


def test_csv_no_billable_freelancer_has_no_row(tc, db, sample_project):
    # Schedule set, but no invoices at all: no row, matching the
    # page — and no misleading phrase.
    db.add_freelancer("No Billable", split_pct=70.0,
                      payout_cadence="weekly",
                      payout_day=TODAY.isoweekday())
    rows = _csv_rows(tc.get("/payouts.csv"))
    assert rows == [DASHBOARD_PAYOUTS_CSV_COLUMNS]


def test_csv_empty_roster_header_only(tc, db, sample_project):
    rows = _csv_rows(tc.get("/payouts.csv"))
    assert rows == [DASHBOARD_PAYOUTS_CSV_COLUMNS]


def test_csv_formula_injection_neutralized(tc, db, sample_project):
    # A freelancer name that starts with "=" must not reach the
    # spreadsheet as a live formula.
    _paid_freelancer(db, sample_project, "=2+2",
                     day=TODAY.isoweekday())
    rows = _csv_rows(tc.get("/payouts.csv"))
    assert _by_name(rows)["'=2+2"][1:] == ["due", "1", TODAY.isoformat()]


def test_csv_bare_library_call():
    rows = dashboard_payouts_csv([
        {"name": "Due Dana", "status": "due", "payout_currencies": 2,
         "missed_payout_date": None, "next_payout_date": "2026-12-09"},
        {"name": "Settled Sara", "status": "settled",
         "payout_currencies": 1, "missed_payout_date": None,
         "next_payout_date": "2026-12-11"},
    ])
    parsed = list(csv.reader(io.StringIO(rows)))
    assert parsed[0] == DASHBOARD_PAYOUTS_CSV_COLUMNS
    assert parsed[1] == ["Due Dana", "due", "2", "2026-12-09"]
    assert parsed[2] == ["Settled Sara", "settled", "1", ""]
    assert dashboard_payouts_csv([]) == (
        "freelancer,payout_status,payout_currencies,payout_date\n")


def test_csv_token_auth(authed_tc):
    r = authed_tc.get("/payouts.csv")
    assert r.status_code == 401
    r = authed_tc.get("/payouts.csv",
                      headers={"Authorization": f"Bearer {DASH_TOKEN}"})
    assert r.status_code == 200
    assert _by_name(_csv_rows(r))["Due Dana"][1] == "due"


def test_csv_query_token_sets_cookie(authed_tc):
    # Like /invoices.csv, a ?token= visit to /payouts.csv sets the
    # cookie so the Download CSV link keeps working afterwards.
    r = authed_tc.get(f"/payouts.csv?token={DASH_TOKEN}")
    assert r.status_code == 200
    assert "invoiceguard_dashboard_token" in r.headers.get("set-cookie", "")
    assert authed_tc.get("/payouts.csv").status_code == 200


def test_index_page_download_csv_link_carries_projection(tc, db,
                                                        sample_project):
    _paid_freelancer(db, sample_project, "Due Dana",
                     day=TODAY.isoweekday())
    r = tc.get("/?as_of=2026-12-01")
    assert r.status_code == 200
    assert "/payouts.csv?as_of=2026-12-01" in r.text
    r = tc.get("/")
    assert r.status_code == 200
    assert 'href="/payouts.csv"' in r.text
