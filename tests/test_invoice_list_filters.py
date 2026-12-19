"""Agency-mode slice #59: `invoice list` filters.

`payment list` (v0.65.0) filters by invoice / client /
freelancer, but `invoice list` itself only filtered by
freelancer: "show me this client's sent invoices" or "what is
still draft on this project" meant scanning the whole book (or
opening `client show` / `project show` and reading around the
totals). This slice adds `--status`, `--client`, and
`--project`, combining (AND) with the existing `--freelancer`;
the `--csv` export carries exactly the listed rows, unknown ids
are clean errors, and an empty result prints `no invoices
found` instead of silence. Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli


def _seed(db, sample_project):
    """Acme project with sent + draft invoices (one attributed),
    plus another client's paid invoice. Returns the ids."""
    fid = db.add_freelancer("Ali R.", "ali@example.test")
    sent = db.add_invoice(sample_project["id"], "milestone",
                          100_000, "USD", status="sent",
                          due_date="2026-12-01")
    db.assign_invoice_freelancer(sent, fid)
    draft = db.add_invoice(sample_project["id"], "final",
                           50_000, "USD", status="draft")
    cid = db.add_client("Euro Co", "pay@euro.test")
    pid = db.add_project(cid, "Brand", 50_000, "EUR",
                         50.0, 1.5, 15, "contract")
    paid = db.add_invoice(pid, "final", 50_000, "EUR",
                          status="paid", due_date="2026-11-01")
    return {"fid": fid, "sent": sent, "draft": draft,
            "client": cid, "project": pid, "paid": paid}


def _list(*extra):
    return CliRunner().invoke(cli, ["invoice", "list", *extra])


class TestInvoiceListFilters:
    def test_status_filter(self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--status", "sent")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert lines[0].startswith(f"#{ids['sent']:>3}  milestone")
        assert "[Ali R.]" in lines[0]

    def test_client_and_project_filters(self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--client", str(sample_project["client_id"]))
        assert res.exit_code == 0, res.output
        assert f"#{ids['sent']:>3}" in res.output
        assert f"#{ids['draft']:>3}" in res.output
        assert f"#{ids['paid']:>3}" not in res.output
        res = _list("--project", str(ids["project"]))
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert lines[0].startswith(f"#{ids['paid']:>3}  final")

    def test_filters_combine_and_empty_intersection(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--status", "sent",
                    "--client", str(sample_project["client_id"]),
                    "--freelancer", str(ids["fid"]))
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 1
        # Right status, wrong client: empty, and said out loud.
        res = _list("--status", "sent",
                    "--client", str(ids["client"]))
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no invoices found"

    def test_library_read_filters(self, db, sample_project):
        ids = _seed(db, sample_project)
        rows = db.list_invoices(status="draft")
        assert [r["id"] for r in rows] == [ids["draft"]]
        rows = db.list_invoices(client_id=ids["client"])
        assert [r["id"] for r in rows] == [ids["paid"]]
        assert rows[0]["client_id"] == ids["client"]
        rows = db.list_invoices(project_id=sample_project["id"],
                                freelancer_id=ids["fid"])
        assert [r["id"] for r in rows] == [ids["sent"]]
        assert len(db.list_invoices()) == 3

    def test_unknown_ids_and_bad_status_are_clean_errors(
            self, db, sample_project):
        _seed(db, sample_project)
        for extra, needle in (
                (("--client", "999"), "no client #999"),
                (("--project", "999"), "no project #999"),
                (("--freelancer", "999"), "no freelancer #999"),
                (("--status", "bogus"), "Invalid value")):
            res = _list(*extra)
            assert res.exit_code != 0
            assert needle in res.output

    def test_csv_exports_exactly_the_filtered_rows(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--status", "paid", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.DictReader(io.StringIO(res.output)))
        assert len(rows) == 1
        assert int(rows[0]["invoice_id"]) == ids["paid"]
        assert rows[0]["status"] == "paid"
        # Empty intersection: header-only CSV, no text line.
        res = _list("--status", "void", "--csv", "-")
        assert res.exit_code == 0, res.output
        assert list(csv.DictReader(io.StringIO(res.output))) == []
        assert "no invoices found" not in res.output

    def test_empty_book_says_so(self, db, sample_project):
        res = _list()
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no invoices found"
