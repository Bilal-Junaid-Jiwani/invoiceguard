"""Agency-mode slice #67: `project list` currency filter.

`invoice list` (v0.72.0), `payment list` (v0.71.0), `payout list`
(v0.70.0) and `agency summary` (v0.73.0) filter by currency, but
`project list` itself — the book the invoices hang off — only
restricted by client / contract acknowledgment: "which EUR projects
still have no contract acknowledgment" meant scanning every project
line. This slice gives the project book the same filter discipline
the ledgers already have. Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import PROJECT_LIST_CSV_COLUMNS


def _seed(db, sample_project):
    """Acme: sample USD project (no-ack) + an acked USD one; another
    client's EUR project and a lowercase-stored eur one."""
    acked = db.add_project(sample_project["client_id"],
                           "Logo refresh", 50_000, "USD",
                           50.0, 1.5, 15, "contract")
    db.ack_contract(acked)
    cid = db.add_client("Euro Co", "pay@euro.test")
    eur = db.add_project(cid, "Brand", 50_000, "EUR",
                         50.0, 1.5, 15, "contract")
    lower = db.add_project(cid, "Packaging", 30_000, "eur",
                           50.0, 1.5, 15, "contract")
    return {"acked": acked, "client": cid, "eur": eur, "lower": lower}


def _list(*extra):
    return CliRunner().invoke(cli, ["project", "list", *extra])


class TestProjectListCurrencyFilter:
    def test_currency_filter_case_insensitive(self, db, sample_project):
        _seed(db, sample_project)
        # Lowercase query, surrounding space, lowercase-stored code.
        res = _list("--currency", " eur ")
        assert res.exit_code == 0, res.output
        assert "Brand" in res.output
        assert "Packaging" in res.output
        assert "Website redesign" not in res.output
        assert "Logo refresh" not in res.output
        res = _list("--currency", "USD")
        assert res.exit_code == 0, res.output
        assert "Website redesign" in res.output
        assert "Logo refresh" in res.output
        assert "Brand" not in res.output

    def test_blank_currency_is_no_restriction(self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--currency", "  ")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 4

    def test_filters_combine_and_empty_intersection(
            self, db, sample_project):
        ids = _seed(db, sample_project)
        res = _list("--client", str(ids["client"]), "--no-ack",
                    "--currency", "eur")
        assert res.exit_code == 0, res.output
        assert len(res.output.strip().splitlines()) == 2
        # Euro Co has no USD project; Acme has no acked EUR project.
        res = _list("--client", str(ids["client"]),
                    "--currency", "USD")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no projects found"
        res = _list("--ack", "--currency", "EUR")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no projects found"

    def test_library_read(self, db, sample_project):
        ids = _seed(db, sample_project)
        rows = db.list_projects(currency="eur")
        assert [r["id"] for r in rows] == [ids["eur"], ids["lower"]]
        assert rows[0]["client_name"] == "Euro Co"
        assert [r["id"] for r in db.list_projects(
            currency=" usd ", contract_ack=True)] == [ids["acked"]]
        assert len(db.list_projects(currency="")) == 4
        # Unfiltered callers are unchanged.
        assert len(db.list_projects()) == 4

    def test_filtered_csv_exports_exactly_listed_rows(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--currency", "EUR", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == PROJECT_LIST_CSV_COLUMNS
        assert [r[1] for r in rows[1:]] == ["Brand", "Packaging"]
        assert "no projects found" not in res.output

    def test_empty_filtered_csv_is_header_only(
            self, db, sample_project):
        _seed(db, sample_project)
        res = _list("--currency", "GBP", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [PROJECT_LIST_CSV_COLUMNS]
