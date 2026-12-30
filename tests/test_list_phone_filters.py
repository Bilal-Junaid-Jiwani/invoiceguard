"""Agency-mode slice #70: `client list` / `freelancer list` phone filters.

Both lists filter by email presence (v0.68.0 / v0.69.0), but neither
could answer the SMS/WhatsApp question: "which clients can
`invoice notify` not reach for lack of a phone" (or which
freelancers have no phone on file) meant scanning every line for a
blank phone column. This slice adds `--has-phone` / `--no-phone` to
both lists, combining (AND) with the existing filters; the `--csv`
exports carry exactly the listed rows, and an empty filtered result
is said out loud. Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import (
    CLIENT_LIST_CSV_COLUMNS,
    FREELANCER_LIST_CSV_COLUMNS,
)


def _seed_clients(db, sample_client):
    """Acme (email, no phone) + a reachable client, a phone-less
    email-less client, and a blank-phone client. Returns the ids."""
    reachable = db.add_client("Reachable Co", "pay@reachable.test",
                              "+15551234567")
    no_phone = db.add_client("No Phone Co")
    blank = db.add_client("Blank Phone Co", "pay@blank.test", "  ")
    return {"acme": sample_client["id"], "reachable": reachable,
            "no_phone": no_phone, "blank": blank}


def _seed_freelancers(db):
    """A scheduled freelancer with a phone, a phone-less scheduled
    one, a blank-phone unscheduled one, and an unscheduled one
    with a phone. Returns the ids."""
    scheduled = db.add_freelancer(
        "Nadia B.", email="nadia@example.test", phone="+15551230001",
        payout_cadence="weekly", payout_day=3)
    no_phone = db.add_freelancer(
        "Omar T.", payout_cadence="monthly", payout_day=1)
    blank = db.add_freelancer("Blank Phone", email="blank@example.test",
                              phone="  ")
    unscheduled = db.add_freelancer(
        "Noor F.", email="noor@example.test", phone="+15551230002")
    return {"scheduled": scheduled, "no_phone": no_phone,
            "blank": blank, "unscheduled": unscheduled}


def _clients(*extra):
    return CliRunner().invoke(cli, ["client", "list", *extra])


def _freelancers(*extra):
    return CliRunner().invoke(cli, ["freelancer", "list", *extra])


class TestClientListPhoneFilter:
    def test_has_and_no_phone_filters(self, db, sample_client):
        _seed_clients(db, sample_client)
        res = _clients("--has-phone")
        assert res.exit_code == 0, res.output
        assert "Reachable Co" in res.output
        assert "+15551234567" in res.output
        assert "Acme Corp" not in res.output
        assert "No Phone Co" not in res.output
        # A blank phone is no phone: notify cannot reach it either.
        assert "Blank Phone Co" not in res.output
        res = _clients("--no-phone")
        assert res.exit_code == 0, res.output
        assert "Acme Corp" in res.output
        assert "No Phone Co" in res.output
        assert "Blank Phone Co" in res.output
        assert "Reachable Co" not in res.output

    def test_phone_filter_combines_and_empty_intersection(
            self, db, sample_client):
        _seed_clients(db, sample_client)
        res = _clients("--has-email", "--no-phone")
        assert res.exit_code == 0, res.output
        assert "Acme Corp" in res.output
        assert "Blank Phone Co" in res.output
        assert "Reachable Co" not in res.output
        assert "No Phone Co" not in res.output
        # Nobody here is both email-less and phone-reachable: the
        # empty intersection is said out loud, not silent.
        res = _clients("--no-email", "--has-phone")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no clients found"

    def test_library_read(self, db, sample_client):
        ids = _seed_clients(db, sample_client)
        assert [r["id"] for r in db.list_clients(
            has_phone=True)] == [ids["reachable"]]
        assert [r["id"] for r in db.list_clients(
            has_phone=False)] == [ids["acme"], ids["no_phone"],
                                  ids["blank"]]
        assert [r["id"] for r in db.list_clients(
            has_email=True, has_phone=False)] == [ids["acme"],
                                                   ids["blank"]]
        # Unfiltered callers are unchanged.
        assert len(db.list_clients()) == 4

    def test_filtered_csv_exports_exactly_listed_rows(
            self, db, sample_client):
        _seed_clients(db, sample_client)
        res = _clients("--no-phone", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == CLIENT_LIST_CSV_COLUMNS
        assert [r[1] for r in rows[1:]] == [
            "Acme Corp", "No Phone Co", "Blank Phone Co"]
        assert all(r[3].strip() == "" for r in rows[1:])
        assert "no clients found" not in res.output

    def test_empty_filtered_csv_is_header_only(self, db):
        db.add_client("Acme Corp", "billing@acme.test")
        res = _clients("--has-phone", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [CLIENT_LIST_CSV_COLUMNS]


class TestFreelancerListPhoneFilter:
    def test_has_and_no_phone_filters(self, db):
        _seed_freelancers(db)
        res = _freelancers("--has-phone")
        assert res.exit_code == 0, res.output
        assert "Nadia B." in res.output
        assert "Noor F." in res.output
        assert "Omar T." not in res.output
        # A blank phone is no phone.
        assert "Blank Phone" not in res.output
        res = _freelancers("--no-phone")
        assert res.exit_code == 0, res.output
        assert "Omar T." in res.output
        assert "Blank Phone" in res.output
        assert "Nadia B." not in res.output
        assert "Noor F." not in res.output

    def test_phone_filter_combines_and_empty_intersection(self, db):
        _seed_freelancers(db)
        res = _freelancers("--has-schedule", "--no-phone")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "Omar T." in lines[0]
        res = _freelancers("--no-schedule", "--has-phone")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "Noor F." in lines[0]
        # Nobody here is both email-less and phone-reachable.
        res = _freelancers("--no-email", "--has-phone")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no freelancers found"

    def test_library_read(self, db):
        ids = _seed_freelancers(db)
        assert [r["id"] for r in db.list_freelancers(
            has_phone=True)] == [ids["scheduled"], ids["unscheduled"]]
        assert [r["id"] for r in db.list_freelancers(
            has_phone=False)] == [ids["no_phone"], ids["blank"]]
        assert [r["id"] for r in db.list_freelancers(
            has_schedule=True, has_phone=False)] == [ids["no_phone"]]
        # Unfiltered callers are unchanged.
        assert len(db.list_freelancers()) == 4

    def test_filtered_csv_exports_exactly_listed_rows(self, db):
        _seed_freelancers(db)
        res = _freelancers("--has-phone", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == FREELANCER_LIST_CSV_COLUMNS
        assert [r[1] for r in rows[1:]] == ["Nadia B.", "Noor F."]
        # Free-text cells are neutralized, so the leading + is
        # apostrophe-prefixed exactly as in an unfiltered export.
        assert [r[3] for r in rows[1:]] == ["'+15551230001",
                                            "'+15551230002"]
        assert "no freelancers found" not in res.output

    def test_empty_filtered_csv_is_header_only(self, db):
        db.add_freelancer("Nadia B.", email="nadia@example.test")
        res = _freelancers("--has-phone", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [FREELANCER_LIST_CSV_COLUMNS]

    def test_empty_roster_phone_filter_says_so(self, db):
        # A filtered empty roster is said out loud (an unfiltered
        # empty roster still prints nothing, as before).
        res = _freelancers("--no-phone")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no freelancers found"
        res = _freelancers()
        assert res.exit_code == 0, res.output
        assert res.output.strip() == ""
