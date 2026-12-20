"""Agency-mode slice #60: `project list` filters.

`invoice list` (v0.66.0) filters by status / client / project /
freelancer, but `project list` itself still showed the whole book:
"which of this client's projects still have no contract
acknowledgment" — the exact check before chasing a deposit —
meant scanning every project, or opening `client show` and reading
around the totals. This slice adds `--client` and `--ack` /
`--no-ack`, combining (AND); the `--csv` export carries exactly
the listed rows, an unknown client id is a clean error, and an
empty result prints `no projects found` instead of silence.
Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import PROJECT_LIST_CSV_COLUMNS


def _seed(db, sample_project):
    """Acme: sample project (no-ack) + an acked one; another
    client's no-ack project. Returns the ids."""
    acked = db.add_project(sample_project["client_id"],
                           "Logo refresh", 50_000, "USD",
                           50.0, 1.5, 15, "contract")
    db.ack_contract(acked)
    cid = db.add_client("Euro Co", "pay@euro.test")
    other = db.add_project(cid, "Brand", 50_000, "EUR",
                           50.0, 1.5, 15, "contract")
    return {"acked": acked, "client": cid, "other": other}


def _list(*extra):
    return CliRunner().invoke(cli, ["project", "list", *extra])


class TestProjectListFilters:
    def test_client_filter(self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--client", str(sample_project["client_id"]))
        assert res.exit_code == 0, res.output
        assert "Website redesign" in res.output
        assert "Logo refresh" in res.output
        assert "Brand" not in res.output
        res = _list("--client", str(ids["client"]))
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert lines[0].startswith(f"#{ids['other']:>3}  Brand")

    def test_ack_and_no_ack_filters(self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--ack")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "Logo refresh" in lines[0] and "[ack]" in lines[0]
        res = _list("--no-ack")
        assert res.exit_code == 0, res.output
        assert "Website redesign" in res.output
        assert "Brand" in res.output
        assert "Logo refresh" not in res.output
        assert ids["acked"]  # seeded acked project exists

    def test_filters_combine_and_empty_intersection(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--client", str(sample_project["client_id"]),
                    "--no-ack")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "Website redesign" in lines[0]
        # Euro Co has no acked project: empty, and said out loud.
        res = _list("--client", str(ids["client"]), "--ack")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no projects found"

    def test_library_read(self, db, sample_project):
        ids = _seed(db, sample_project)
        rows = db.list_projects(
            client_id=sample_project["client_id"],
            contract_ack=False)
        assert [r["id"] for r in rows] == [sample_project["id"]]
        assert rows[0]["client_name"] == "Acme Corp"
        assert [r["id"] for r in db.list_projects(
            contract_ack=True)] == [ids["acked"]]
        # Unfiltered callers are unchanged.
        assert len(db.list_projects()) == 3

    def test_unknown_client_is_clean_error(self, db, sample_project):
        res = _list("--client", "999")
        assert res.exit_code != 0
        assert "no client #999" in res.output
        assert "Traceback" not in res.output

    def test_filtered_csv_exports_exactly_listed_rows(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--client", str(sample_project["client_id"]),
                    "--no-ack", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == PROJECT_LIST_CSV_COLUMNS
        assert len(rows) == 2  # header + the one listed project
        assert rows[1][1] == "Website redesign"
        assert rows[1][5] == "no-ack"
        assert "no projects found" not in res.output

    def test_empty_filtered_csv_is_header_only(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--client", str(ids["client"]), "--ack",
                    "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [PROJECT_LIST_CSV_COLUMNS]

    def test_empty_book_says_so(self, db):
        res = _list()
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no projects found"
