"""Agency-mode slice #47: CSV export for the `invoice report` aggregates.

Slices #31–#46 put a CSV export on every read-only view, and 0.50.0
claimed "every read-only view in the app that prints facts is now a
spreadsheet" — but that was not literally true for `invoice report`:
its text view prints three aggregate sections no CSV carried (the
aging buckets per currency, the by-client totals, and the
by-freelancer totals with payout timing), so an accountant handed
`--csv` still had to retype the aging summary. This slice adds
`--summary-csv PATH` (``-`` prints to stdout) with one row per
aggregate, plus the missing trailing `bucket` column on the
per-invoice `--csv` rows (the report already computed it). Read-only.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.contracts import render_contract
from invoiceguard.reports import (
    invoice_report_summary_csv,
    invoices_csv,
    receivables_report,
)


def _invoice(db, project, cents, status, freelancer_id=None,
             currency="USD", due_date="2026-01-01"):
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
    return fid


def _upcoming_freelancer(db, project, name="Omar T."):
    """Monthly day 15, paid after the missed Oct 15 run: upcoming."""
    fid = db.add_freelancer(name, split_pct=50.0,
                            payout_cadence="monthly", payout_day=15)
    iid = _invoice(db, project, 100_000, "sent", fid)
    db.record_payment(iid, 80_000, method="bank")
    db.record_payout(fid, 10_000, "USD", paid_at="2026-10-20")
    return fid


def _summary_rows(*extra):
    res = CliRunner().invoke(cli, ["invoice", "report", *extra,
                                   "--summary-csv", "-"])
    assert res.exit_code == 0, res.output
    return list(csv.reader(io.StringIO(res.output)))


def _aging(rows, currency="USD"):
    return [r for r in rows[1:]
            if r[0] == "aging" and r[1] == currency]


def _section(rows, section):
    return [r for r in rows[1:] if r[0] == section]


HEADER = ["section", "currency", "label", "count", "outstanding",
          "fees", "total_due", "payout_status", "payout_date"]


# The repro book: 1 client, 1 project, freelancer Ali (50% split),
# invoice #1 USD 1000 due 2026-11-01 with a 400 bank payment (36d
# overdue as of 2026-12-07), invoice #2 USD 500 due 2026-12-20.
def _repro_book(db, sample_project):
    fid = db.add_freelancer("Ali", split_pct=50.0,
                            payout_cadence="monthly", payout_day=15)
    i1 = _invoice(db, sample_project, 100_000, "sent", fid,
                  due_date="2026-11-01")
    db.record_payment(i1, 40_000, method="bank")
    _invoice(db, sample_project, 50_000, "sent", fid,
             due_date="2026-12-20")
    return fid


def test_summary_csv_header_and_aging_rows(db, sample_project):
    _repro_book(db, sample_project)
    rows = _summary_rows("--as-of", "2026-12-07")
    assert rows[0] == HEADER
    aging = _aging(rows)
    # Every bucket in display order, including zero-count ones, then
    # the totals line — the same numbers the text aging section prints.
    assert [r[2] for r in aging] == [
        "Current (not yet due)", "1-30 days overdue",
        "31-60 days overdue", "61-90 days overdue",
        "90+ days overdue", "total",
    ]
    assert aging[0][3:] == ["1", "500.00", "0.00", "500.00", "", ""]
    assert aging[1][3:] == ["0", "0.00", "0.00", "0.00", "", ""]
    assert aging[2][3:] == ["1", "600.00", "0.00", "600.00", "", ""]
    assert aging[3][3:] == ["0", "0.00", "0.00", "0.00", "", ""]
    assert aging[4][3:] == ["0", "0.00", "0.00", "0.00", "", ""]
    assert aging[5][3:] == ["2", "1100.00", "0.00", "1100.00", "", ""]
    clients = _section(rows, "by_client")
    assert clients == [["by_client", "USD", "Acme Corp", "2",
                        "1100.00", "0.00", "1100.00", "", ""]]
    freelancers = _section(rows, "by_freelancer")
    assert freelancers == [["by_freelancer", "USD", "Ali", "2",
                            "1100.00", "0.00", "1100.00",
                            "overdue", "2026-11-15"]]


def test_summary_csv_multi_currency_buckets_split(db, sample_project):
    _invoice(db, sample_project, 100_000, "sent", currency="USD")
    _invoice(db, sample_project, 50_000, "sent", currency="EUR",
             due_date="2026-12-20")
    rows = _summary_rows("--as-of", "2026-12-07")
    # Buckets split per currency, currencies sorted; each currency
    # gets its own totals line.
    eur = _aging(rows, "EUR")
    assert eur[0][3:] == ["1", "500.00", "0.00", "500.00", "", ""]
    assert eur[4][3:] == ["0", "0.00", "0.00", "0.00", "", ""]
    assert eur[5][3:] == ["1", "500.00", "0.00", "500.00", "", ""]
    usd = _aging(rows, "USD")
    assert usd[0][3:] == ["0", "0.00", "0.00", "0.00", "", ""]
    # Due 2026-01-01, as of 2026-12-07: 340 days overdue, so the 1.5%
    # monthly late fee has accrued past the 15-day grace (160.55).
    assert usd[4][3:] == ["1", "1000.00", "160.55", "1160.55", "", ""]
    assert usd[5][3:] == ["1", "1000.00", "160.55", "1160.55", "", ""]
    clients = _section(rows, "by_client")
    # By-client rows sort by total due desc, across currencies.
    assert [c[1] for c in clients] == ["USD", "EUR"]


def test_summary_csv_by_client_order(db, sample_project):
    _invoice(db, sample_project, 50_000, "sent", due_date="2026-12-20")
    beta_id = db.add_client("Beta LLC", "beta@test")
    contract = render_contract("Beta LLC", "beta@test", "Logo",
                               100_000, "USD", 50.0, 1.5, 15)
    beta_pid = db.add_project(beta_id, "Logo", 100_000, "USD",
                              50.0, 1.5, 15, contract)
    beta_proj = db.get_project(beta_pid)
    _invoice(db, beta_proj, 200_000, "sent", due_date="2026-12-20")
    rows = _summary_rows("--as-of", "2026-12-07")
    clients = _section(rows, "by_client")
    assert [c[2] for c in clients] == ["Beta LLC", "Acme Corp"]
    assert clients[0][3:] == ["1", "2000.00", "0.00", "2000.00", "", ""]
    assert clients[1][3:] == ["1", "500.00", "0.00", "500.00", "", ""]


def test_summary_csv_by_freelancer_timing(db, sample_project):
    _split_freelancer(db, sample_project)  # weekly Wed, due 2026-10-28
    _upcoming_freelancer(db, sample_project)
    # 70% of 90,000 collected is 63,000 — paid in full, so settled.
    _split_freelancer(db, sample_project, name="Settled S.",
                      paid_cents=90_000, payout_cents=63_000,
                      cadence="monthly", day=15)
    fid = db.add_freelancer("No Sched", split_pct=70.0)
    iid = _invoice(db, sample_project, 100_000, "sent", fid)
    db.record_payment(iid, 90_000, method="bank")
    _invoice(db, sample_project, 50_000, "sent")  # unassigned
    rows = _summary_rows("--as-of", "2026-10-28")
    by_name = {r[2]: r for r in _section(rows, "by_freelancer")}
    assert by_name["Ali R."][7:] == ["due", "2026-10-28"]
    assert by_name["Omar T."][7:] == ["upcoming", "2026-11-15"]
    assert by_name["Settled S."][7:] == ["settled", ""]
    assert by_name["No Sched"][7:] == ["no schedule", ""]
    assert by_name["unassigned"][7:] == ["", ""]
    assert by_name["unassigned"][3] == "1"


def test_summary_csv_as_of_projection(db, sample_project):
    _split_freelancer(db, sample_project, cadence="monthly", day=15)
    due = _summary_rows("--as-of", "2026-10-15")
    ali = [r for r in _section(due, "by_freelancer")
           if r[2] == "Ali R."][0]
    assert ali[7:] == ["due", "2026-10-15"]
    overdue = _summary_rows("--as-of", "2026-10-31")
    ali = [r for r in _section(overdue, "by_freelancer")
           if r[2] == "Ali R."][0]
    assert ali[7:] == ["overdue", "2026-10-15"]


def test_summary_csv_freelancer_filter_composes(db, sample_project):
    fid = _split_freelancer(db, sample_project)
    _upcoming_freelancer(db, sample_project)
    rows = _summary_rows("--as-of", "2026-10-28",
                         "--freelancer", str(fid))
    assert [r[2] for r in _section(rows, "by_freelancer")] == ["Ali R."]
    assert [r[2] for r in _section(rows, "by_client")] == ["Acme Corp"]
    assert _aging(rows)[5][3] == "1"  # totals line: 1 invoice


def test_summary_csv_file_and_stdout(db, sample_project, tmp_path):
    _repro_book(db, sample_project)
    path = tmp_path / "summary.csv"
    res = CliRunner().invoke(cli, ["invoice", "report",
                                   "--as-of", "2026-12-07",
                                   "--summary-csv", str(path)])
    assert res.exit_code == 0, res.output
    assert f"wrote report summary CSV: {path}" in res.output
    assert "receivables report (as of 2026-12-07)" in res.output
    file_rows = list(csv.reader(io.StringIO(path.read_text())))
    assert file_rows[0] == HEADER
    assert len(file_rows) == 9  # header + 6 aging + 1 client + 1 freelancer
    # Stdout mode prints the CSV instead of the text report.
    res = CliRunner().invoke(cli, ["invoice", "report",
                                   "--as-of", "2026-12-07",
                                   "--summary-csv", "-"])
    assert res.exit_code == 0, res.output
    assert "receivables report" not in res.output
    assert list(csv.reader(io.StringIO(res.output)))[0] == HEADER


def test_summary_csv_three_stdouts_is_clean_error(home):
    res = CliRunner().invoke(cli, ["invoice", "report",
                                   "--csv", "-", "--payments-csv", "-",
                                   "--summary-csv", "-"])
    assert res.exit_code != 0
    assert "only one CSV" in res.output


def test_summary_csv_empty_book(home):
    rows = _summary_rows("--as-of", "2026-12-07")
    assert rows == [HEADER]
    res = CliRunner().invoke(cli, ["invoice", "report",
                                   "--as-of", "2026-12-07",
                                   "--summary-csv", "-"])
    assert res.exit_code == 0, res.output
    # Stdout CSV replaces the text report, so the "no open invoices"
    # line is checked on the plain text run instead.
    res = CliRunner().invoke(cli, ["invoice", "report",
                                   "--as-of", "2026-12-07"])
    assert "no open invoices" in res.output


def test_summary_csv_formula_injection_neutralized(db, sample_project):
    evil_cid = db.add_client('=HYPERLINK("http://evil.test","x")',
                             "evil@acme.test")
    contract = render_contract('=HYPERLINK("http://evil.test","x")',
                               "evil@acme.test", "Site", 100_000,
                               "USD", 50.0, 1.5, 15)
    evil_pid = db.add_project(evil_cid, "Site", 100_000, "USD",
                              50.0, 1.5, 15, contract)
    _invoice(db, db.get_project(evil_pid), 100_000, "sent")
    rows = _summary_rows("--as-of", "2026-12-07")
    clients = _section(rows, "by_client")
    assert clients[0][2].startswith("'=")


def test_summary_csv_bare_library_call(db, sample_project):
    _repro_book(db, sample_project)
    rep = receivables_report(db, as_of="2026-12-07")
    rows = list(csv.reader(io.StringIO(invoice_report_summary_csv(rep))))
    assert rows[0] == HEADER
    assert [r[2] for r in rows[1:7]] == [
        "Current (not yet due)", "1-30 days overdue",
        "31-60 days overdue", "61-90 days overdue",
        "90+ days overdue", "total",
    ]
    # A hand-built report dict works too — no DB needed.
    hand = {
        "buckets": {"USD": [
            {"key": k, "label": lbl, "count": 1,
             "outstanding_cents": 100, "fees_cents": 0,
             "total_cents": 100}
            for k, lbl in [("current", "Current (not yet due)"),
                           ("1-30", "1-30 days overdue"),
                           ("31-60", "31-60 days overdue"),
                           ("61-90", "61-90 days overdue"),
                           ("90+", "90+ days overdue")]
        ]},
        "totals": {"USD": {"count": 1, "outstanding_cents": 100,
                           "fees_cents": 0, "total_cents": 100}},
        "by_client": [{"client_name": "Acme", "currency": "USD",
                       "count": 1, "outstanding_cents": 100,
                       "fees_cents": 0, "total_cents": 100}],
        "by_freelancer": [{"freelancer_name": "Ali",
                           "freelancer_id": 7, "currency": "USD",
                           "count": 1, "outstanding_cents": 100,
                           "fees_cents": 0, "total_cents": 100}],
    }
    timing = {(7, "USD"): {"payout_status": "due",
                           "next_payout_date": "2026-12-09"}}
    rows = list(csv.reader(
        io.StringIO(invoice_report_summary_csv(hand, timing=timing))))
    assert rows[6] == ["aging", "USD", "total", "1",
                       "1.00", "0.00", "1.00", "", ""]
    assert rows[7] == ["by_client", "USD", "Acme", "1",
                       "1.00", "0.00", "1.00", "", ""]
    assert rows[8] == ["by_freelancer", "USD", "Ali", "1",
                       "1.00", "0.00", "1.00", "due", "2026-12-09"]


def test_per_invoice_csv_bucket_column(db, sample_project):
    # The report already computed the bucket per row; the export
    # dropped it. The new trailing column carries it.
    _repro_book(db, sample_project)
    rep = receivables_report(db, as_of="2026-12-07")
    rows = list(csv.reader(io.StringIO(invoices_csv(rep["rows"]))))
    assert rows[0][16] == "bucket"
    by_id = {r[0]: r for r in rows[1:]}
    assert by_id["1"][16] == "31-60"
    assert by_id["2"][16] == "current"
