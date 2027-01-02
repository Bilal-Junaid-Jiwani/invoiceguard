"""Agency-mode slice #73: `invoice list` assigned filter.

`invoice list` filters by status / client / project / freelancer
(v0.66.0) and currency / kind (v0.72.0), but `--freelancer ID`
only answers "whose", never "nobody's": an invoice attributed to
no freelancer never enters earnings, payout suggestions, or a
pay run, yet finding those invoices meant scanning every line
for a missing [freelancer] tag. This slice gives the book the
attribution axis. Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import INVOICE_LIST_CSV_COLUMNS


def _seed(db, sample_project):
    """Sample USD project: assigned deposit + unassigned final;
    another client's EUR project: assigned milestone + unassigned
    deposit."""
    fl = db.add_freelancer("Ana")
    deposit = db.add_invoice(sample_project["id"], "deposit",
                             100_000, "USD", "sent")
    db.assign_invoice_freelancer(deposit, fl)
    final = db.add_invoice(sample_project["id"], "final",
                           100_000, "USD", "draft")
    cid = db.add_client("Euro Co", "pay@euro.test")
    pid = db.add_project(cid, "Brand", 50_000, "EUR",
                         50.0, 1.5, 15, "contract")
    milestone = db.add_invoice(pid, "milestone", 25_000, "EUR", "sent")
    db.assign_invoice_freelancer(milestone, fl)
    euro_deposit = db.add_invoice(pid, "deposit", 25_000, "EUR", "sent")
    return {"freelancer": fl, "client": cid, "deposit": deposit,
            "final": final, "milestone": milestone,
            "euro_deposit": euro_deposit}


def _list(*extra):
    return CliRunner().invoke(cli, ["invoice", "list", *extra])


class TestInvoiceListAssignedFilter:
    def test_assigned_and_unassigned(self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--assigned")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 2
        assert "[Ana]" in res.output
        assert "final" not in res.output
        res = _list("--unassigned")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 2
        assert "[Ana]" not in res.output
        assert "final" in res.output

    def test_filters_combine_and_empty_intersection(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--unassigned", "--currency", "eur",
                    "--kind", "deposit")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 1
        assert "Brand" in res.output
        # A specific freelancer plus --unassigned is empty by
        # construction, said out loud; so is assigned + draft here.
        res = _list("--freelancer", str(ids["freelancer"]),
                    "--unassigned")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no invoices found"
        res = _list("--assigned", "--status", "draft")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no invoices found"

    def test_library_read(self, db, sample_project):
        ids = _seed(db, sample_project)
        rows = db.list_invoices(assigned=True)
        assert [r["id"] for r in rows] == [ids["deposit"],
                                           ids["milestone"]]
        assert rows[0]["freelancer_name"] == "Ana"
        assert [r["id"] for r in db.list_invoices(assigned=False)] == [
            ids["final"], ids["euro_deposit"]]
        assert [r["id"] for r in db.list_invoices(
            assigned=False, client_id=ids["client"])] == [
            ids["euro_deposit"]]
        # Unfiltered callers are unchanged.
        assert len(db.list_invoices()) == 4

    def test_assigning_moves_invoice_across_filter(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        assert ids["final"] in [
            r["id"] for r in db.list_invoices(assigned=False)]
        db.assign_invoice_freelancer(ids["final"], ids["freelancer"])
        assert ids["final"] in [
            r["id"] for r in db.list_invoices(assigned=True)]
        assert ids["final"] not in [
            r["id"] for r in db.list_invoices(assigned=False)]
        # Clearing the attribution moves it back.
        db.assign_invoice_freelancer(ids["final"], None)
        assert ids["final"] in [
            r["id"] for r in db.list_invoices(assigned=False)]

    def test_filtered_csv_exports_exactly_listed_rows(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--unassigned", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == INVOICE_LIST_CSV_COLUMNS
        assert [int(r[0]) for r in rows[1:]] == [
            ids["final"], ids["euro_deposit"]]
        # Empty filtered export is header-only, no text line.
        res = _list("--assigned", "--status", "draft", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [INVOICE_LIST_CSV_COLUMNS]

    def test_empty_book_and_unknown_freelancer(self, db):
        res = _list("--unassigned")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no invoices found"
        res = _list("--assigned", "--freelancer", "999")
        assert res.exit_code != 0
        assert "no freelancer #999" in res.output
