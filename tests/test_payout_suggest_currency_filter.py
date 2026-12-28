"""Agency-mode slice #68: `payout suggest` currency filter.

`payout settle` has restricted by currency since v0.13.0, but
`payout suggest` — the preview of exactly that run — only restricted
by freelancer: "what would `settle --currency EUR` record" meant
scanning every currency line and filtering by eye. This slice gives
the preview the same filter discipline the ledgers already have, and
routes `settle` itself through it: settle's own exact-match filter
silently missed a lowercase-stored `eur` row (and a blank code
filtered everything out), so preview and run could disagree.
Read-only for `suggest`; `settle` behavior is unchanged except that
its currency match is now case-insensitive like every other filter.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import (PAYOUT_SUGGESTIONS_CSV_COLUMNS,
                                  payout_suggestions)


def _seed(db, sample_project):
    """Ali (70% split): USD suggestion + lowercase-stored eur one.
    Sana (no split): EUR still-held balance."""
    ali = db.add_freelancer("Ali R.", split_pct=70.0)
    for currency, paid in (("USD", 90_000), ("eur", 40_000)):
        iid = db.add_invoice(sample_project["id"], "final", 100_000,
                             currency, status="sent",
                             due_date="2026-01-01")
        db.assign_invoice_freelancer(iid, ali)
        db.record_payment(iid, paid, method="bank")
    sana = db.add_freelancer("Sana K.")
    iid = db.add_invoice(sample_project["id"], "final", 100_000,
                         "EUR", status="sent", due_date="2026-01-01")
    db.assign_invoice_freelancer(iid, sana)
    db.record_payment(iid, 50_000, method="bank")
    return {"ali": ali, "sana": sana}


def _suggest(*extra):
    return CliRunner().invoke(cli, ["payout", "suggest", *extra])


class TestPayoutSuggestCurrencyFilter:
    def test_currency_filter_case_insensitive(self, db, sample_project):
        _seed(db, sample_project)
        # Lowercase query, surrounding space, lowercase-stored code.
        res = _suggest("--currency", " eur ")
        assert res.exit_code == 0, res.output
        assert "Ali R." in res.output
        assert "Sana K." in res.output
        assert "USD" not in res.output
        res = _suggest("--currency", "USD")
        assert res.exit_code == 0, res.output
        assert "Ali R." in res.output
        assert "Sana K." not in res.output

    def test_blank_currency_is_no_restriction(self, db, sample_project):
        _seed(db, sample_project)
        res = _suggest("--currency", "  ")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 3

    def test_filters_combine_and_empty_intersection(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _suggest("--freelancer", str(ids["ali"]),
                       "--currency", "eur")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 1
        assert "280.00" in res.output
        # Sana has no USD suggestion; nobody has a GBP one.
        res = _suggest("--freelancer", str(ids["sana"]),
                       "--currency", "USD")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payout suggestions"
        res = _suggest("--currency", "GBP")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payout suggestions"

    def test_library_read(self, db, sample_project):
        ids = _seed(db, sample_project)
        rows = payout_suggestions(db, currency=" eur ")
        assert [(r["freelancer_id"], r["currency"]) for r in rows] == [
            (ids["sana"], "EUR"), (ids["ali"], "eur")]
        assert [r["currency"] for r in payout_suggestions(
            db, ids["ali"], currency="usd")] == ["USD"]
        assert len(payout_suggestions(db, currency="")) == 3
        # Unfiltered callers are unchanged.
        assert len(payout_suggestions(db)) == 3

    def test_filtered_csv_exports_exactly_listed_rows(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _suggest("--currency", "EUR", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == PAYOUT_SUGGESTIONS_CSV_COLUMNS
        assert [r[2] for r in rows[1:]] == ["EUR", "eur"]
        assert "no payout suggestions" not in res.output

    def test_empty_filtered_csv_is_header_only(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _suggest("--currency", "GBP", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [PAYOUT_SUGGESTIONS_CSV_COLUMNS]

    def test_settle_currency_match_agrees_with_preview(
            self, db, sample_project):
        """`settle --currency EUR` must record the lowercase-stored
        eur suggestion the preview shows — before this slice its
        exact-match filter silently skipped it."""
        _seed(db, sample_project)
        res = CliRunner().invoke(
            cli, ["payout", "settle", "--currency", "EUR", "--dry-run"])
        assert res.exit_code == 0, res.output
        assert "would settle" in res.output
        assert "eur" in res.output
        assert "280.00" in res.output
        assert "USD" not in res.output

    def test_settle_blank_currency_is_no_restriction(
            self, db, sample_project):
        _seed(db, sample_project)
        res = CliRunner().invoke(
            cli, ["payout", "settle", "--currency", "  ", "--dry-run"])
        assert res.exit_code == 0, res.output
        assert res.output.count("would settle") == 2
