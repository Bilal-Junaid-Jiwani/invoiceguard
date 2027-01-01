"""Agency-mode slice #72: `project list` signed filter.

`project list` filters by client / contract acknowledgment (v0.67.0)
and currency (v0.74.0), but acknowledgment is not a signature: a
client can ack the deposit link without ever e-signing, and a pending
signing link looks exactly like no link at all in the list. "Which
projects still have no e-signature" — the chase list before work
starts — meant running `project sign-status` once per project. This
slice gives the project book the signature axis. Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import PROJECT_LIST_CSV_COLUMNS

FAKE_IMAGE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"


def _seed(db, sample_project):
    """Sample USD project (no-ack, unsigned) + an acked-but-unsigned
    USD one; another client's signed EUR project and a EUR one with
    only a pending signing link."""
    acked = db.add_project(sample_project["client_id"],
                           "Logo refresh", 50_000, "USD",
                           50.0, 1.5, 15, "contract")
    db.ack_contract(acked)
    cid = db.add_client("Euro Co", "pay@euro.test")
    signed = db.add_project(cid, "Brand", 50_000, "EUR",
                            50.0, 1.5, 15, "contract")
    token = db.create_signature_request(signed)
    db.sign_contract(token, "Euro Client", FAKE_IMAGE)
    pending = db.add_project(cid, "Packaging", 30_000, "EUR",
                             50.0, 1.5, 15, "contract")
    db.create_signature_request(pending)
    return {"acked": acked, "client": cid,
            "signed": signed, "pending": pending}


def _list(*extra):
    return CliRunner().invoke(cli, ["project", "list", *extra])


class TestProjectListSignedFilter:
    def test_signed_and_unsigned(self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--signed")
        assert res.exit_code == 0, res.output
        assert "Brand" in res.output
        assert "Website redesign" not in res.output
        # Acked is not signed; a pending link is not signed either.
        assert "Logo refresh" not in res.output
        assert "Packaging" not in res.output
        res = _list("--unsigned")
        assert res.exit_code == 0, res.output
        assert "Website redesign" in res.output
        assert "Logo refresh" in res.output
        assert "Packaging" in res.output
        assert "Brand" not in res.output

    def test_filters_combine_and_empty_intersection(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--client", str(ids["client"]), "--unsigned",
                    "--currency", "eur")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 1
        assert "Packaging" in res.output
        # Signing implies ack, so signed + no-ack is empty, said
        # out loud; Euro Co has no unsigned USD project either.
        res = _list("--signed", "--no-ack")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no projects found"
        res = _list("--client", str(ids["client"]), "--unsigned",
                    "--currency", "USD")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no projects found"

    def test_library_read(self, db, sample_project):
        ids = _seed(db, sample_project)
        rows = db.list_projects(signed=True)
        assert [r["id"] for r in rows] == [ids["signed"]]
        assert rows[0]["client_name"] == "Euro Co"
        assert [r["id"] for r in db.list_projects(signed=False)] == [
            sample_project["id"], ids["acked"], ids["pending"]]
        assert [r["id"] for r in db.list_projects(
            signed=False, contract_ack=True)] == [ids["acked"]]
        # Unfiltered callers are unchanged.
        assert len(db.list_projects()) == 4

    def test_signing_moves_project_across_filter(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        assert ids["pending"] in [
            r["id"] for r in db.list_projects(signed=False)]
        token = db.create_signature_request(ids["pending"])
        db.sign_contract(token, "Euro Client", FAKE_IMAGE)
        assert [r["id"] for r in db.list_projects(signed=True)] == [
            ids["signed"], ids["pending"]]
        assert ids["pending"] not in [
            r["id"] for r in db.list_projects(signed=False)]

    def test_second_signed_row_does_not_duplicate(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        # A project signed twice (e.g. re-signed after a scope
        # change) still lists once.
        db.conn.execute(
            "INSERT INTO signatures(project_id, token, status, "
            "signer_name, created_at, signed_at) "
            "VALUES (?, 'second-token', 'signed', 'Euro Client', "
            "'2027-01-01T00:00:00', '2027-01-01T00:00:00')",
            (ids["signed"],))
        db.conn.commit()
        assert [r["id"] for r in db.list_projects(signed=True)] == [
            ids["signed"]]

    def test_filtered_csv_exports_exactly_listed_rows(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--unsigned", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == PROJECT_LIST_CSV_COLUMNS
        assert [r[1] for r in rows[1:]] == [
            "Website redesign", "Logo refresh", "Packaging"]
        # Empty filtered export is header-only, no text line.
        res = _list("--signed", "--currency", "USD", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [PROJECT_LIST_CSV_COLUMNS]

    def test_empty_book_and_unknown_client(self, db):
        res = _list("--unsigned")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no projects found"
        res = _list("--signed", "--client", "999")
        assert res.exit_code != 0
        assert "no client #999" in res.output
