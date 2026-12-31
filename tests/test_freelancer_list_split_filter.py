"""Agency-mode slice #71: `freelancer list` split filter.

The roster filters by email presence (v0.69.0), payout schedule
(v0.69.0) and phone (v0.77.0), but not by the axis that decides
whether `payout settle` pays someone at all: a freelancer with no
revenue split set is skipped by settle and never gets a suggested
payout, yet finding those freelancers meant scanning every roster
line for a missing split marker. This slice adds `--has-split` /
`--no-split`, combining (AND) with the existing filters; the
`--csv` export carries exactly the listed rows, and an empty
filtered result is said out loud. A 0% split is a set split.
Read-only.
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import FREELANCER_LIST_CSV_COLUMNS


def _seed(db):
    """A scheduled freelancer with a split, a scheduled one without
    a split, an unscheduled 0%-split one, and an unscheduled
    split-less one with no email. Returns the ids."""
    split = db.add_freelancer(
        "Nadia B.", email="nadia@example.test", split_pct=40.0,
        payout_cadence="weekly", payout_day=3)
    no_split = db.add_freelancer(
        "Omar T.", email="omar@example.test",
        payout_cadence="monthly", payout_day=1)
    zero = db.add_freelancer(
        "Zero Split", email="zero@example.test", split_pct=0.0)
    bare = db.add_freelancer("Bare Roster")
    return {"split": split, "no_split": no_split, "zero": zero,
            "bare": bare}


def _list(*extra):
    return CliRunner().invoke(cli, ["freelancer", "list", *extra])


class TestFreelancerListSplitFilter:
    def test_has_and_no_split_filters(self, db):
        _seed(db)
        res = _list("--has-split")
        assert res.exit_code == 0, res.output
        assert "Nadia B." in res.output
        # A 0% split is set, not missing.
        assert "Zero Split" in res.output
        assert "Omar T." not in res.output
        assert "Bare Roster" not in res.output
        res = _list("--no-split")
        assert res.exit_code == 0, res.output
        assert "Omar T." in res.output
        assert "Bare Roster" in res.output
        assert "Nadia B." not in res.output
        assert "Zero Split" not in res.output

    def test_split_filter_combines_and_empty_intersection(self, db):
        _seed(db)
        res = _list("--has-schedule", "--no-split")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "Omar T." in lines[0]
        res = _list("--no-schedule", "--has-split")
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        assert len(lines) == 1
        assert "Zero Split" in lines[0]
        # Nobody here is both email-less and split-set: the empty
        # intersection is said out loud, not silent.
        res = _list("--no-email", "--has-split")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no freelancers found"

    def test_library_read(self, db):
        ids = _seed(db)
        assert [r["id"] for r in db.list_freelancers(
            has_split=True)] == [ids["split"], ids["zero"]]
        assert [r["id"] for r in db.list_freelancers(
            has_split=False)] == [ids["no_split"], ids["bare"]]
        assert [r["id"] for r in db.list_freelancers(
            has_schedule=True, has_split=False)] == [ids["no_split"]]
        # Unfiltered callers are unchanged.
        assert len(db.list_freelancers()) == 4

    def test_set_split_moves_freelancer_across_filter(self, db):
        ids = _seed(db)
        db.set_freelancer_split(ids["bare"], 25.0)
        assert [r["id"] for r in db.list_freelancers(
            has_split=False)] == [ids["no_split"]]
        res = _list("--has-split")
        assert res.exit_code == 0, res.output
        assert "Bare Roster" in res.output

    def test_filtered_csv_exports_exactly_listed_rows(self, db):
        _seed(db)
        res = _list("--no-split", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows[0] == FREELANCER_LIST_CSV_COLUMNS
        assert [r[1] for r in rows[1:]] == ["Omar T.", "Bare Roster"]
        assert all(r[4] == "" for r in rows[1:])
        assert "no freelancers found" not in res.output
        res = _list("--has-split", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert [r[1] for r in rows[1:]] == ["Nadia B.", "Zero Split"]
        assert [float(r[4]) for r in rows[1:]] == [40.0, 0.0]

    def test_empty_filtered_csv_is_header_only(self, db):
        db.add_freelancer("Nadia B.", email="nadia@example.test",
                          split_pct=40.0)
        res = _list("--no-split", "--csv", "-")
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert rows == [FREELANCER_LIST_CSV_COLUMNS]

    def test_empty_roster_split_filter_says_so(self, db):
        # A filtered empty roster is said out loud (an unfiltered
        # empty roster still prints nothing, as before).
        res = _list("--no-split")
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no freelancers found"
        res = _list()
        assert res.exit_code == 0, res.output
        assert res.output.strip() == ""
