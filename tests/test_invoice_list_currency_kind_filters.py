"""Agency-mode slice #65: `invoice list` currency/kind filters.

`payment list` (v0.71.0) and `payout list` (v0.70.0) filter by
currency, but `invoice list` itself — the book both ledgers hang
off — only restricted by status / client / project / freelancer:
"what is still open in EUR" or "which deposit invoices are
unpaid" meant scanning every invoice line. This slice adds
`--currency` (case-insensitive code, the same discipline the
ledgers use) and `--kind` (`deposit` / `milestone` / `final`),
combining (AND) with the existing filters; the `--csv` export
carries exactly the listed rows and an empty result prints
`no invoices found`. Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli


def _seed(db, sample_project):
    """USD deposit (sent) + USD final (draft) on the sample
    project, EUR final (paid) + EUR milestone (sent, stored
    lowercase currency) for another client. Returns the ids."""
    deposit = db.add_invoice(sample_project["id"], "deposit",
                             100_000, "USD", status="sent",
                             due_date="2026-12-01")
    draft = db.add_invoice(sample_project["id"], "final",
                           50_000, "USD", status="draft")
    cid = db.add_client("Euro Co", "pay@euro.test")
    pid = db.add_project(cid, "Brand", 50_000, "EUR",
                         50.0, 1.5, 15, "contract")
    paid = db.add_invoice(pid, "final", 50_000, "EUR",
                          status="paid", due_date="2026-11-01")
    milestone = db.add_invoice(pid, "milestone", 25_000, "eur",
                               status="sent",
                               due_date="2026-12-15")
    return {"deposit": deposit, "draft": draft, "client": cid,
            "project": pid, "paid": paid, "milestone": milestone}


def _list(*extra):
    return CliRunner().invoke(cli, ["invoice", "list", *extra])


class TestInvoiceListCurrencyKindFilters:
    def test_currency_filter_case_insensitive(self, db,
                                              sample_project):
        ids = _seed(db, sample_project)
        # Lowercase query matches both stored cases, id order.
        res = _list("--currency", "eur")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 2
        assert lines[0].startswith(f"#{ids['paid']:>3}  final")
        assert lines[1].startswith(f"#{ids['milestone']:>3}  milestone")
        res = _list("--currency", " USD ")
        assert res.exit_code == 0, res.output
        assert f"#{ids['deposit']:>3}" in res.output
        assert f"#{ids['paid']:>3}" not in res.output

    def test_kind_filter(self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--kind", "final")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 2
        assert lines[0].startswith(f"#{ids['draft']:>3}  final")
        assert lines[1].startswith(f"#{ids['paid']:>3}  final")
        res = _list("--kind", "deposit")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 1
        assert f"#{ids['deposit']:>3}" in res.output

    def test_filters_combine_and_empty_intersection(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        # "What is still open in EUR": currency + status.
        res = _list("--currency", "EUR", "--status", "sent")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert lines[0].startswith(f"#{ids['milestone']:>3}")
        # Currency + kind + client all agree on one row.
        res = _list("--currency", "usd", "--kind", "deposit",
                    "--client", str(sample_project["client_id"]))
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 1
        # Right kind, wrong currency: empty, and said out loud.
        res = _list("--currency", "EUR", "--kind", "deposit")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no invoices found"

    def test_library_read_filters(self, db, sample_project):
        ids = _seed(db, sample_project)
        rows = db.list_invoices(currency="eur")
        assert [r["id"] for r in rows] == [ids["paid"],
                                           ids["milestone"]]
        rows = db.list_invoices(kind="final", currency="USD")
        assert [r["id"] for r in rows] == [ids["draft"]]
        # A blank currency is no restriction, as on the ledgers.
        assert len(db.list_invoices(currency="  ")) == 4
        assert len(db.list_invoices()) == 4

    def test_bad_kind_is_clean_error(self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--kind", "bogus")
        assert res.exit_code != 0
        assert "Invalid value" in res.output

    def test_csv_exports_exactly_the_filtered_rows(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--currency", "EUR", "--kind", "final",
                    "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.DictReader(io.StringIO(res.output)))
        assert len(rows) == 1
        assert int(rows[0]["invoice_id"]) == ids["paid"]
        assert rows[0]["kind"] == "final"
        assert rows[0]["currency"] == "EUR"
        # Empty intersection: header-only CSV, no text line.
        res = _list("--currency", "GBP", "--csv", "-")
        assert res.exit_code == 0, res.output
        assert list(csv.DictReader(io.StringIO(res.output))) == []
        assert "no invoices found" not in res.output

    def test_empty_book_says_so(self, db, sample_project):
        res = _list("--currency", "EUR")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no invoices found"
