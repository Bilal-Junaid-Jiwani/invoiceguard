"""Agency-mode slice #63: `payout list` filters.

`invoice list` (v0.66.0), `project list` (v0.67.0), `client list`
(v0.68.0) and `freelancer list` (v0.69.0) all filter, but
`payout list` itself only restricted to one freelancer: "what went
out in EUR" or "what did we pay by bank transfer" — the exact
questions when reconciling the ledger against a bank statement —
meant scanning every payout line. This slice adds `--currency`
and `--method`, combining (AND) with the existing `--freelancer`;
the `--csv` export carries exactly the listed rows, and a filtered
result with nothing in it prints `no payouts found` instead of
silence (an unfiltered empty ledger still prints nothing, as
before). Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import PAYOUT_CSV_COLUMNS


def _collected(db, project, fid, currency, paid_cents):
    iid = db.add_invoice(project["id"], "final", 100_000, currency,
                         status="sent", due_date="2026-01-01")
    db.assign_invoice_freelancer(iid, fid)
    db.record_payment(iid, paid_cents, method="bank")


def _seed(db, project):
    """Ali paid in USD (bank transfer + bank + no method) and EUR
    (wise); Sana paid in EUR (Bank Transfer, capitalised)."""
    ali = db.add_freelancer("Ali R.")
    _collected(db, project, ali, "USD", 90_000)
    _collected(db, project, ali, "EUR", 80_000)
    sana = db.add_freelancer("Sana K.")
    _collected(db, project, sana, "EUR", 70_000)
    ids = {}
    ids["ali_usd_transfer"] = db.record_payout(
        ali, 10_000, "USD", paid_at="2026-09-01",
        method="bank transfer")["id"]
    ids["ali_eur_wise"] = db.record_payout(
        ali, 20_000, "EUR", paid_at="2026-10-01",
        method="wise")["id"]
    ids["sana_eur_transfer"] = db.record_payout(
        sana, 15_000, "EUR", paid_at="2026-10-15",
        method="Bank Transfer")["id"]
    ids["ali_usd_bank"] = db.record_payout(
        ali, 5_000, "USD", paid_at="2026-11-01",
        method="bank")["id"]
    ids["ali_usd_none"] = db.record_payout(
        ali, 3_000, "USD", paid_at="2026-11-15")["id"]
    return {"ali": ali, "sana": sana, **ids}


def _list(*extra):
    return CliRunner().invoke(cli, ["payout", "list", *extra])


class TestPayoutListFilters:
    def test_currency_filter_case_insensitive(self, db,
                                              sample_project):
        _seed(db, sample_project)
        res = _list("--currency", "eur")
        assert res.exit_code == 0, res.output
        assert "EUR" in res.output
        assert "USD" not in res.output
        assert "Sana K." in res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 2
        # Newest first, as before.
        assert "Sana K." in lines[0]
        assert "Ali R." in lines[1]

    def test_method_filter_exact_and_case_insensitive(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--method", " BANK TRANSFER ")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        # Ali's "bank transfer" and Sana's "Bank Transfer" match;
        # Ali's plain "bank" and method-less payouts do not.
        assert len(lines) == 2
        assert "Sana K." in lines[0]
        assert "Ali R." in lines[1]
        res = _list("--method", "bank")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "50.00" in lines[0]

    def test_filters_combine_and_empty_intersection(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--freelancer", str(ids["ali"]),
                    "--currency", "EUR", "--method", "wise")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "200.00" in lines[0]
        # Sana has no USD payout — said out loud, not silence.
        res = _list("--freelancer", str(ids["sana"]),
                    "--currency", "USD")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payouts found"
        # A currency nobody was paid in is the same.
        res = _list("--currency", "GBP")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payouts found"

    def test_library_read(self, db, sample_project):
        ids = _seed(db, sample_project)
        rows = db.list_payouts(currency="eur")
        assert [r["id"] for r in rows] == [
            ids["sana_eur_transfer"], ids["ali_eur_wise"]]
        rows = db.list_payouts(method="Bank Transfer")
        assert [r["id"] for r in rows] == [
            ids["sana_eur_transfer"], ids["ali_usd_transfer"]]
        rows = db.list_payouts(freelancer_id=ids["ali"],
                               currency="USD", method="bank")
        assert [r["id"] for r in rows] == [ids["ali_usd_bank"]]
        # A blank currency / method is no restriction, and
        # unfiltered callers are unchanged.
        assert len(db.list_payouts(currency=" ", method="")) == 5
        assert len(db.list_payouts()) == 5
        assert len(db.list_payouts(ids["ali"])) == 4

    def test_filtered_csv_exports_exactly_listed_rows(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--currency", "EUR", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == PAYOUT_CSV_COLUMNS
        assert len(rows) == 3  # header + the two listed rows
        assert all(r[2] == "EUR" for r in rows[1:])
        assert "no payouts found" not in res.output

    def test_empty_filtered_csv_is_header_only(self, db,
                                               sample_project):
        _seed(db, sample_project)
        res = _list("--method", "cash", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [PAYOUT_CSV_COLUMNS]

    def test_empty_ledger_silent_unfiltered(self, db):
        res = _list()
        assert res.exit_code == 0, res.output
        assert res.output.strip() == ""
        # ...but a filter over the empty ledger says so.
        res = _list("--currency", "EUR")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payouts found"

    def test_unknown_freelancer_still_clean_error(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--freelancer", "999", "--currency", "EUR")
        assert res.exit_code != 0
        assert "no freelancer #999" in res.output
