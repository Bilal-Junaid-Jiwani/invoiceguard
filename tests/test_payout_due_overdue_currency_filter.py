"""Agency-mode slice #69: `payout due` / `payout overdue` currency filter.

`payout settle-due` / `payout settle-overdue` have restricted by
currency since v0.17.0 / v0.19.0, but `payout due` / `payout overdue`
themselves — the previews of exactly those runs — only restricted
by freelancer: "what would `settle-due --currency EUR` record" meant
scanning every currency line and filtering by eye. This slice gives
both previews the same filter discipline the ledgers already have,
and routes the settle commands through it so preview and run cannot
disagree. It also fixes `payout_overdue`'s paid-since check, whose
exact-match currency comparison missed a payout recorded as `EUR`
against a lowercase-stored `eur` suggestion, reporting a covered
missed run as still overdue. Read-only for `due` / `overdue`.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import (PAY_RUN_CSV_COLUMNS, payout_due,
                                  payout_overdue)

# 2026-10-28 is a Wednesday (ISO weekday 3).


def _seed(db, sample_project):
    """Ali (70% split, weekly Wed): USD + lowercase-stored eur
    suggestions, due 2026-10-28, missed-run overdue on 2026-10-29.
    Sana (no split, monthly day 15): EUR still-held balance, missed
    run 2026-10-15, so overdue on 2026-10-29 but never due then."""
    ali = db.add_freelancer("Ali R.", split_pct=70.0,
                            payout_cadence="weekly", payout_day=3)
    for currency, paid in (("USD", 90_000), ("eur", 40_000)):
        iid = db.add_invoice(sample_project["id"], "final", 100_000,
                             currency, status="sent",
                             due_date="2026-01-01")
        db.assign_invoice_freelancer(iid, ali)
        db.record_payment(iid, paid, method="bank")
    sana = db.add_freelancer("Sana K.", payout_cadence="monthly",
                             payout_day=15)
    iid = db.add_invoice(sample_project["id"], "final", 100_000,
                         "EUR", status="sent", due_date="2026-01-01")
    db.assign_invoice_freelancer(iid, sana)
    db.record_payment(iid, 50_000, method="bank")
    return {"ali": ali, "sana": sana}


def _run(*args):
    return CliRunner().invoke(cli, ["payout", *args])


class TestPayoutDueCurrencyFilter:
    def test_due_currency_case_insensitive(self, db, sample_project):
        _seed(db, sample_project)
        # Lowercase query, surrounding space, lowercase-stored code.
        res = _run("due", "--as-of", "2026-10-28",
                   "--currency", " eur ")
        assert res.exit_code == 0, res.output
        assert "Ali R." in res.output
        assert "280.00" in res.output
        assert "USD" not in res.output
        res = _run("due", "--as-of", "2026-10-28",
                   "--currency", "USD")
        assert res.exit_code == 0, res.output
        assert "630.00" in res.output
        assert "eur" not in res.output

    def test_due_blank_currency_is_no_restriction(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _run("due", "--as-of", "2026-10-28",
                   "--currency", "  ")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 2

    def test_due_filters_combine_and_empty_intersection(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _run("due", "--as-of", "2026-10-28",
                   "--freelancer", str(ids["ali"]),
                   "--currency", "eur")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 1
        # Sana is not due on the 28th in any currency; nobody is
        # due in GBP. Both empty results are said out loud.
        res = _run("due", "--as-of", "2026-10-28",
                   "--freelancer", str(ids["sana"]),
                   "--currency", "EUR")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payouts due"
        res = _run("due", "--as-of", "2026-10-28",
                   "--currency", "GBP")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payouts due"

    def test_due_filtered_csv_exports_exactly_listed_rows(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _run("due", "--as-of", "2026-10-28",
                   "--currency", "EUR", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == PAY_RUN_CSV_COLUMNS
        assert [r[2] for r in rows[1:]] == ["eur"]
        res = _run("due", "--as-of", "2026-10-28",
                   "--currency", "GBP", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [PAY_RUN_CSV_COLUMNS]


class TestPayoutOverdueCurrencyFilter:
    def test_overdue_currency_case_insensitive(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _run("overdue", "--as-of", "2026-10-29",
                   "--currency", " eur ")
        assert res.exit_code == 0, res.output
        assert "Ali R." in res.output
        assert "Sana K." in res.output
        assert "USD" not in res.output
        res = _run("overdue", "--as-of", "2026-10-29",
                   "--currency", "USD")
        assert res.exit_code == 0, res.output
        assert "Ali R." in res.output
        assert "Sana K." not in res.output

    def test_overdue_blank_and_empty(self, db, sample_project):
        _seed(db, sample_project)
        res = _run("overdue", "--as-of", "2026-10-29",
                   "--currency", "  ")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 3
        res = _run("overdue", "--as-of", "2026-10-29",
                   "--currency", "GBP")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no overdue payouts"

    def test_paid_since_missed_run_matches_currency_case(
            self, db, sample_project):
        """A payout recorded as EUR (record_payout normalizes the
        code) on the missed-run date covers a lowercase-stored eur
        suggestion — before this slice the exact-match paid-since
        check reported the covered run as still overdue."""
        ids = _seed(db, sample_project)
        db.record_payout(ids["ali"], 1_000, "EUR",
                         paid_at="2026-10-28")  # the missed Wed run
        rows = payout_overdue(db, ids["ali"], as_of="2026-10-29")
        assert [r["currency"] for r in rows] == ["USD"]


class TestLibraryAndSettleAgreement:
    def test_library_reads(self, db, sample_project):
        ids = _seed(db, sample_project)
        rows = payout_due(db, as_of="2026-10-28", currency=" eur ")
        assert [(r["freelancer_id"], r["currency"]) for r in rows] == [
            (ids["ali"], "eur")]
        rows = payout_overdue(db, as_of="2026-10-29", currency="eur")
        assert {(r["freelancer_id"], r["currency"]) for r in rows} == {
            (ids["ali"], "eur"), (ids["sana"], "EUR")}
        # Blank and unfiltered callers are unchanged.
        assert len(payout_due(db, as_of="2026-10-28",
                              currency="")) == 2
        assert len(payout_due(db, as_of="2026-10-28")) == 2
        assert len(payout_overdue(db, as_of="2026-10-29")) == 3

    def test_settle_due_currency_agrees_with_preview(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _run("settle-due", "--as-of", "2026-10-28",
                   "--currency", "EUR", "--dry-run")
        assert res.exit_code == 0, res.output
        assert "would settle" in res.output
        assert "eur" in res.output
        assert "280.00" in res.output
        assert "USD" not in res.output

    def test_settle_overdue_currency_agrees_with_preview(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _run("settle-overdue", "--as-of", "2026-10-29",
                   "--currency", " eur ", "--dry-run")
        assert res.exit_code == 0, res.output
        assert "would settle" in res.output
        assert "280.00" in res.output
        assert "USD" not in res.output
        # Blank currency on settle is no restriction either.
        res = _run("settle-overdue", "--as-of", "2026-10-29",
                   "--currency", "  ", "--dry-run")
        assert res.exit_code == 0, res.output
        assert res.output.count("would settle") == 2
