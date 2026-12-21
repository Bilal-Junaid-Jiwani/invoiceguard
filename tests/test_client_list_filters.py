"""Agency-mode slice #61: `client list` filters.

`project list` (v0.67.0) filters by client / contract
acknowledgment and `invoice list` (v0.66.0) by status / client /
project / freelancer, but `client list` itself still showed the
whole book: "which clients will dunning skip for lack of an email"
or "who is on a custom dunning policy" meant scanning every client
for a blank email column or a `[dunning ...]` marker. This slice
adds `--has-email` / `--no-email` and `--custom-dunning` /
`--default-dunning`, combining (AND); the `--csv` export carries
exactly the listed rows, and an empty result prints
`no clients found` instead of silence. Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import CLIENT_LIST_CSV_COLUMNS


def _seed(db, sample_client):
    """Acme (email, default policy) + an email-less client with a
    disabled stage, a blank-email client, and a custom-policy
    client with email. Returns the ids."""
    no_mail = db.add_client("No Mail Co")
    db.set_client_dunning_policy(no_mail, day7=0)
    blank = db.add_client("Blank Mail Co", "  ")
    custom = db.add_client("Custom Co", "pay@custom.test")
    db.set_client_dunning_policy(custom, day1=3)
    return {"acme": sample_client["id"], "no_mail": no_mail,
            "blank": blank, "custom": custom}


def _list(*extra):
    return CliRunner().invoke(cli, ["client", "list", *extra])


class TestClientListFilters:
    def test_has_and_no_email_filters(self, db, sample_client):
        _seed(db, sample_client)
        res = _list("--has-email")
        assert res.exit_code == 0, res.output
        assert "Acme Corp" in res.output
        assert "Custom Co" in res.output
        assert "No Mail Co" not in res.output
        # A blank email is no email: dunning would skip it too.
        assert "Blank Mail Co" not in res.output
        res = _list("--no-email")
        assert res.exit_code == 0, res.output
        assert "No Mail Co" in res.output
        assert "Blank Mail Co" in res.output
        assert "Acme Corp" not in res.output
        assert "Custom Co" not in res.output

    def test_custom_and_default_dunning_filters(
            self, db, sample_client):
        _seed(db, sample_client)
        res = _list("--custom-dunning")
        assert res.exit_code == 0, res.output
        assert "No Mail Co" in res.output  # day7=off is an override
        assert "[dunning day7=off]" in res.output
        assert "Custom Co" in res.output
        assert "Acme Corp" not in res.output
        assert "Blank Mail Co" not in res.output
        res = _list("--default-dunning")
        assert res.exit_code == 0, res.output
        assert "Acme Corp" in res.output
        assert "Blank Mail Co" in res.output
        assert "No Mail Co" not in res.output
        assert "Custom Co" not in res.output

    def test_filters_combine_and_empty_intersection(
            self, db, sample_client):
        _seed(db, sample_client)
        res = _list("--no-email", "--custom-dunning")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "No Mail Co" in lines[0]
        res = _list("--has-email", "--default-dunning")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "Acme Corp" in lines[0]
        # Nobody is both email-less and ... every no-email client
        # here is covered above; ask for an impossible pairing by
        # resetting the override, then the intersection is empty
        # and said out loud.
        db.reset_client_dunning_policy(
            [c["id"] for c in db.list_clients()
             if c["name"] == "No Mail Co"][0])
        res = _list("--no-email", "--custom-dunning")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no clients found"

    def test_library_read(self, db, sample_client):
        ids = _seed(db, sample_client)
        rows = db.list_clients(has_email=False, custom_dunning=True)
        assert [r["id"] for r in rows] == [ids["no_mail"]]
        assert [r["id"] for r in db.list_clients(
            custom_dunning=False)] == [ids["acme"], ids["blank"]]
        assert [r["id"] for r in db.list_clients(
            has_email=True)] == [ids["acme"], ids["custom"]]
        # Unfiltered callers are unchanged.
        assert len(db.list_clients()) == 4

    def test_filtered_csv_exports_exactly_listed_rows(
            self, db, sample_client):
        _seed(db, sample_client)
        res = _list("--no-email", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == CLIENT_LIST_CSV_COLUMNS
        assert len(rows) == 3  # header + the two listed clients
        assert rows[1][1] == "No Mail Co"
        assert rows[1][5] == "off"  # dunning_day7 override cell
        assert rows[2][1] == "Blank Mail Co"
        assert "no clients found" not in res.output

    def test_empty_filtered_csv_is_header_only(self, db):
        db.add_client("Acme Corp", "billing@acme.test")
        res = _list("--no-email", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [CLIENT_LIST_CSV_COLUMNS]

    def test_empty_book_says_so(self, db):
        res = _list()
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no clients found"
