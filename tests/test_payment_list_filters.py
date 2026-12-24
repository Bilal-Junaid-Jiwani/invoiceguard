"""Agency-mode slice #64: `payment list` filters.

`payout list` (v0.70.0) filters by currency and method, but
`payment list` itself — the money-in mirror — only restricted by
invoice / client / freelancer: "what came in in EUR" or "what did
clients pay by bank transfer" — the exact questions when
reconciling the ledger against a bank statement — meant scanning
every payment line. This slice adds `--currency` and `--method`,
combining (AND) with the existing filters; the `--csv` export
carries exactly the listed rows, and a filtered result with
nothing in it prints `no payments found` (an unfiltered empty
ledger still prints `no payments recorded`, as before). Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import PAYMENT_LIST_CSV_COLUMNS, payment_list


def _pay(db, iid, cents, paid_at, **kw):
    db.record_payment(iid, cents, paid_at=paid_at, **kw)
    return max(db.payments(iid), key=lambda p: p["id"])["id"]


def _seed(db, sample_project):
    """Acme paid in USD (bank transfer + bank + no method); Euro Co
    paid in EUR (Bank Transfer, capitalised, + wise)."""
    usd = db.add_invoice(sample_project["id"], "final", 100_000,
                         "USD", status="sent", due_date="2026-01-01")
    cid = db.add_client("Euro Co", "pay@euro.test")
    pid = db.add_project(cid, "Brand", 100_000, "EUR",
                         50.0, 1.5, 15, "contract")
    eur = db.add_invoice(pid, "final", 100_000, "EUR",
                         status="sent", due_date="2026-01-01")
    ids = {"usd": usd, "eur": eur, "euro_client": cid,
           "acme_client": sample_project["client_id"]}
    ids["usd_transfer"] = _pay(db, usd, 10_000,
                               "2026-09-01T10:00:00",
                               method="bank transfer")
    ids["eur_wise"] = _pay(db, eur, 20_000, "2026-10-01T10:00:00",
                           method="wise")
    ids["eur_transfer"] = _pay(db, eur, 15_000,
                               "2026-10-15T10:00:00",
                               method="Bank Transfer")
    ids["usd_bank"] = _pay(db, usd, 5_000, "2026-11-01T10:00:00",
                           method="bank")
    ids["usd_none"] = _pay(db, usd, 3_000, "2026-11-15T10:00:00",
                           method="")
    return ids


def _list(*extra):
    return CliRunner().invoke(cli, ["payment", "list", *extra])


class TestPaymentListFilters:
    def test_currency_filter_case_insensitive(self, db,
                                              sample_project):
        _seed(db, sample_project)
        res = _list("--currency", "eur")
        assert res.exit_code == 0, res.output
        assert "EUR" in res.output
        assert "USD" not in res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 3  # two payments + their total
        # Newest first, as before.
        assert "150.00" in lines[0]
        assert "200.00" in lines[1]
        assert lines[2] == "total: EUR 350.00 (2 payments)"

    def test_method_filter_exact_and_case_insensitive(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--method", " BANK TRANSFER ")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        # Acme's "bank transfer" and Euro Co's "Bank Transfer"
        # match; Acme's plain "bank" and method-less payments
        # do not. Totals stay per currency.
        assert len(lines) == 4
        assert "Euro Co" in lines[0]
        assert "Acme Corp" in lines[1]
        assert lines[2:] == ["total: EUR 150.00 (1 payment)",
                             "total: USD 100.00 (1 payment)"]
        res = _list("--method", "bank")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 2
        assert "50.00" in lines[0]

    def test_filters_combine_and_empty_intersection(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--client", str(ids["euro_client"]),
                    "--currency", "EUR", "--method", "wise")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 2
        assert "200.00" in lines[0]
        # Euro Co paid nothing in USD — said out loud.
        res = _list("--client", str(ids["euro_client"]),
                    "--currency", "USD")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payments found"
        # A currency nobody paid in is the same.
        res = _list("--currency", "GBP")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payments found"

    def test_library_reads(self, db, sample_project):
        ids = _seed(db, sample_project)
        rows = db.list_payments(currency="eur")
        assert [r["id"] for r in rows] == [
            ids["eur_transfer"], ids["eur_wise"]]
        rows = db.list_payments(method="Bank Transfer")
        assert [r["id"] for r in rows] == [
            ids["eur_transfer"], ids["usd_transfer"]]
        rows = payment_list(db, client_id=ids["acme_client"],
                            currency="USD", method="bank")
        assert [r["id"] for r in rows] == [ids["usd_bank"]]
        # A blank currency / method is no restriction, and
        # unfiltered callers are unchanged.
        assert len(db.list_payments(currency=" ", method="")) == 5
        assert len(db.list_payments()) == 5
        assert len(payment_list(db)) == 5

    def test_filtered_csv_exports_exactly_listed_rows(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--currency", "EUR", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == PAYMENT_LIST_CSV_COLUMNS
        assert len(rows) == 3  # header + the two listed rows
        assert all(r[10] == "EUR" for r in rows[1:])
        assert "no payments found" not in res.output

    def test_empty_filtered_csv_is_header_only(self, db,
                                               sample_project):
        _seed(db, sample_project)
        res = _list("--method", "cash", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [PAYMENT_LIST_CSV_COLUMNS]

    def test_empty_ledger_wording(self, db):
        res = _list()
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payments recorded"
        # ...but a filter over the empty ledger says so.
        res = _list("--currency", "EUR")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payments found"

    def test_unknown_id_still_clean_error(self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--client", "999", "--currency", "EUR")
        assert res.exit_code != 0
        assert "no client #999" in res.output
