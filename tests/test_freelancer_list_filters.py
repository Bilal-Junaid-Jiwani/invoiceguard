"""Agency-mode slice #62: `freelancer list` filters.

`client list` (v0.68.0) filters by email presence / dunning
policy, `project list` (v0.67.0) by client / contract
acknowledgment and `invoice list` (v0.66.0) by status / client /
project / freelancer, but `freelancer list` itself still showed
the whole roster: "who has no payout schedule, so the pay run
will never pick them up" or "who has no email on file" meant
scanning every roster line. This slice adds `--has-email` /
`--no-email` and `--has-schedule` / `--no-schedule`, combining
(AND); the `--csv` export carries exactly the listed rows, and
a filtered result with nobody in it prints
`no freelancers found` instead of silence (an unfiltered empty
roster still prints nothing, as before). Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import FREELANCER_LIST_CSV_COLUMNS


def _seed(db):
    """A scheduled freelancer with email, an email-less scheduled
    one, a blank-email unscheduled one, and an unscheduled one
    with email. Returns the ids."""
    scheduled = db.add_freelancer(
        "Nadia B.", email="nadia@example.test",
        payout_cadence="weekly", payout_day=3)
    no_mail = db.add_freelancer(
        "Omar T.", payout_cadence="monthly", payout_day=1)
    blank = db.add_freelancer("Blank Mail", email="  ")
    unscheduled = db.add_freelancer(
        "Noor F.", email="noor@example.test")
    return {"scheduled": scheduled, "no_mail": no_mail,
            "blank": blank, "unscheduled": unscheduled}


def _list(*extra):
    return CliRunner().invoke(cli, ["freelancer", "list", *extra])


class TestFreelancerListFilters:
    def test_has_and_no_email_filters(self, db):
        _seed(db)
        res = _list("--has-email")
        assert res.exit_code == 0, res.output
        assert "Nadia B." in res.output
        assert "Noor F." in res.output
        assert "Omar T." not in res.output
        # A blank email is no email.
        assert "Blank Mail" not in res.output
        res = _list("--no-email")
        assert res.exit_code == 0, res.output
        assert "Omar T." in res.output
        assert "Blank Mail" in res.output
        assert "Nadia B." not in res.output
        assert "Noor F." not in res.output

    def test_has_and_no_schedule_filters(self, db):
        _seed(db)
        res = _list("--has-schedule")
        assert res.exit_code == 0, res.output
        assert "Nadia B." in res.output
        assert "Omar T." in res.output
        assert "Blank Mail" not in res.output
        assert "Noor F." not in res.output
        res = _list("--no-schedule")
        assert res.exit_code == 0, res.output
        assert "Blank Mail" in res.output
        assert "Noor F." in res.output
        assert "Nadia B." not in res.output
        assert "Omar T." not in res.output

    def test_filters_combine_and_empty_intersection(self, db):
        _seed(db)
        res = _list("--no-email", "--has-schedule")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "Omar T." in lines[0]
        res = _list("--has-email", "--no-schedule")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "Noor F." in lines[0]
        # Give the email-less freelancers emails / clear the
        # schedules away until an intersection is empty — and
        # said out loud.
        db.set_freelancer_email(
            [f["id"] for f in db.list_freelancers()
             if f["name"] == "Omar T."][0], "omar@example.test")
        db.set_freelancer_email(
            [f["id"] for f in db.list_freelancers()
             if f["name"] == "Blank Mail"][0],
            "blank@example.test")
        res = _list("--no-email", "--has-schedule")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no freelancers found"

    def test_library_read(self, db):
        ids = _seed(db)
        rows = db.list_freelancers(has_email=False,
                                   has_schedule=True)
        assert [r["id"] for r in rows] == [ids["no_mail"]]
        assert [r["id"] for r in db.list_freelancers(
            has_schedule=False)] == [ids["blank"],
                                     ids["unscheduled"]]
        assert [r["id"] for r in db.list_freelancers(
            has_email=True)] == [ids["scheduled"],
                                 ids["unscheduled"]]
        # Unfiltered callers are unchanged.
        assert len(db.list_freelancers()) == 4

    def test_filtered_csv_exports_exactly_listed_rows(self, db):
        _seed(db)
        res = _list("--no-schedule", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == FREELANCER_LIST_CSV_COLUMNS
        assert len(rows) == 3  # header + the two listed rows
        assert rows[1][1] == "Blank Mail"
        assert rows[2][1] == "Noor F."
        assert "no freelancers found" not in res.output

    def test_empty_filtered_csv_is_header_only(self, db):
        db.add_freelancer("Nadia B.", email="nadia@example.test",
                          payout_cadence="weekly", payout_day=3)
        res = _list("--no-schedule", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [FREELANCER_LIST_CSV_COLUMNS]

    def test_empty_roster_stays_silent_unfiltered(self, db):
        res = _list()
        assert res.exit_code == 0, res.output
        assert res.output.strip() == ""
        # ...but a filter over the empty roster says so.
        res = _list("--no-schedule")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no freelancers found"
