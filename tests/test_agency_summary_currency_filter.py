"""Agency-mode slice #66: `agency summary` currency filter.

`invoice list` (v0.72.0), `payment list` (v0.71.0) and `payout
list` (v0.70.0) filter by currency, but `agency summary` — the
whole-book view those ledgers roll up into — only restricted to
one freelancer: "what do we owe across the roster in EUR" meant
reading every currency line of every section. This slice adds
`--currency` (case-insensitive code, the same discipline the
ledgers use), combining (AND) with `--freelancer`; the TOTALS
section and the `--csv` export carry exactly the filtered rows,
and a filtered result with nobody in it prints
`no freelancers found`. Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import agency_summary, agency_summary_totals


def _invoice(db, project, cents, freelancer_id, currency="USD"):
    iid = db.add_invoice(project["id"], "final", cents, currency,
                         status="sent", due_date="2026-01-01")
    db.assign_invoice_freelancer(iid, freelancer_id)
    return iid


def _book(db, project):
    """Ali (70% split, USD + EUR), Sana (no split, stored-lowercase
    eur), and a roster freelancer with no billable invoices."""
    ali = db.add_freelancer("Ali R.", split_pct=70.0)
    iid = _invoice(db, project, 100_000, ali, "USD")
    db.record_payment(iid, 90_000, method="bank")
    iid = _invoice(db, project, 40_000, ali, "EUR")
    db.record_payment(iid, 40_000, method="bank")
    sana = db.add_freelancer("Sana K.")
    iid = _invoice(db, project, 50_000, sana, "eur")
    db.record_payment(iid, 50_000, method="bank")
    idle = db.add_freelancer("No Work Yet")
    return ali, sana, idle


def _summary(*extra):
    return CliRunner().invoke(cli, ["agency", "summary", *extra])


class TestAgencySummaryCurrencyFilter:
    def test_currency_filter_case_insensitive(self, db,
                                              sample_project):
        ali, sana, idle = _book(db, sample_project)
        res = _summary("--currency", " eur ")
        assert res.exit_code == 0, res.output
        assert "Ali R." in res.output
        assert "Sana K." in res.output
        assert "No Work Yet" not in res.output
        assert "USD" not in res.output
        assert "TOTALS" in res.output
        # TOTALS carry only the filtered currency; a stored-
        # lowercase code keeps its own totals line, as unfiltered.
        totals = res.output.split("TOTALS", 1)[1]
        assert "400.00" in totals and "500.00" in totals

    def test_filters_combine_empty_intersection(self, db,
                                                sample_project):
        _ali, sana, _idle = _book(db, sample_project)
        res = _summary("--freelancer", str(sana),
                       "--currency", "USD")
        assert res.exit_code == 0, res.output
        assert res.output == "no freelancers found\n"

    def test_library_reads_incl_blank_currency(self, db,
                                               sample_project):
        ali, sana, _idle = _book(db, sample_project)
        rows = agency_summary(db, currency="eur")
        assert {(r["freelancer_id"], r["currency"].upper())
                for r in rows} == {(ali, "EUR"), (sana, "EUR")}
        totals = agency_summary_totals(db, currency="EUR")
        assert set(totals) == {"EUR", "eur"} or set(totals) == {"EUR"}
        assert sum(t["invoiced_cents"]
                   for t in totals.values()) == 90_000
        # A blank code is no restriction, like the ledger filters.
        assert len(agency_summary(db, currency="  ")) == 4
        assert agency_summary(db, currency="GBP") == []
        assert agency_summary_totals(db, currency="GBP") == {}

    def test_filtered_csv_and_header_only_empty(self, db,
                                                sample_project,
                                                tmp_path):
        _book(db, sample_project)
        res = _summary("--currency", "EUR", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0][2] == "currency"
        assert {r[2].upper() for r in rows[1:]} == {"EUR"}
        # Filtered empty: header-only CSV, no text line.
        res = _summary("--currency", "GBP", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert len(rows) == 1
        # Filtered empty to a file: message + header-only file.
        path = tmp_path / "summary.csv"
        res = _summary("--currency", "GBP", "--csv", str(path))
        assert res.exit_code == 0, res.output
        assert "no freelancers found" in res.output
        assert len(path.read_text().strip().splitlines()) == 1

    def test_empty_roster_messages(self, db):
        res = _summary()
        assert res.exit_code == 0, res.output
        assert res.output == "no freelancers on the roster\n"
        res = _summary("--currency", "EUR")
        assert res.exit_code == 0, res.output
        assert res.output == "no freelancers found\n"
