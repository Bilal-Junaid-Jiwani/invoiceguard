"""`payout record --csv` (0.58.0): CSV export for the manual payout.

Slice #49 put a CSV export on the settle runs, but the manual
payout — `payout record`, the one command that records a single
hand-picked amount through the over-payout guard — still printed
its result as one text line only: an operator who paid a freelancer
by hand had no audit artifact of what was recorded beyond the
terminal scrollback. `--csv PATH` writes the same payout as a
spreadsheet: one row with the payout id, the freelancer, the
currency, the amount, the paid date, the method, the note, and the
outcome (`recorded`).
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import PAYOUT_RECORD_CSV_COLUMNS, payout_record_csv

HEADER = ("payout_id,freelancer_id,freelancer,currency,amount,"
          "paid_date,method,note,outcome\n")


def _rows(text):
    return list(csv.reader(io.StringIO(text)))


def _collected(db, project, name="Ali R.", paid_cents=90_000):
    fid = db.add_freelancer(name)
    iid = db.add_invoice(project["id"], "deposit", 100_000, "USD",
                         status="sent")
    db.assign_invoice_freelancer(iid, fid)
    db.record_payment(iid, paid_cents, method="bank")
    return fid


class TestPayoutRecordCsvLibrary:
    def test_header_and_row(self):
        rec = {"id": 7, "freelancer_id": 2, "amount_cents": 25_050,
               "currency": "USD", "paid_at": "2026-12-01T00:00:00",
               "method": "bank transfer", "note": "Sept share"}
        text = payout_record_csv(rec, "Ali R.")
        assert text == (HEADER + "7,2,Ali R.,USD,250.50,2026-12-01,"
                        "bank transfer,Sept share,recorded\n")
        assert _rows(text)[0] == PAYOUT_RECORD_CSV_COLUMNS

    def test_unset_method_and_note_empty(self):
        rec = {"id": 1, "freelancer_id": 1, "amount_cents": 10_000,
               "currency": "EUR", "paid_at": "2026-12-11T09:30:00",
               "method": None, "note": None}
        row = _rows(payout_record_csv(rec))[1]
        assert row == ["1", "1", "", "EUR", "100.00", "2026-12-11",
                       "", "", "recorded"]

    def test_formula_injection_neutralized(self):
        rec = {"id": 1, "freelancer_id": 1, "amount_cents": 100,
               "currency": "USD", "paid_at": "2026-12-11T00:00:00",
               "method": "=cmd", "note": "@evil"}
        row = _rows(payout_record_csv(rec, "=2+5"))[1]
        assert row[2] == "'=2+5"
        assert row[6] == "'=cmd"
        assert row[7] == "'@evil"


class TestPayoutRecordCsvCLI:
    def test_csv_file(self, db, sample_project, tmp_path):
        fid = _collected(db, sample_project)
        path = tmp_path / "payout.csv"
        res = CliRunner().invoke(
            cli, ["payout", "record", "--freelancer", str(fid),
                  "--amount", "250.50", "--paid-at", "2026-12-01",
                  "--method", "bank", "--note", "Sept share",
                  "--csv", str(path)])
        assert res.exit_code == 0, res.output
        assert "payout #1: freelancer #1 USD 250.50 on 2026-12-01" \
            in res.output
        assert f"wrote payout record CSV: {path} (1 row)" in res.output
        assert path.read_text() == (
            HEADER + "1,1,Ali R.,USD,250.50,2026-12-01,bank,"
                     "Sept share,recorded\n")
        assert db.paid_out_cents(fid, "USD") == 25_050

    def test_csv_stdout_replaces_text(self, db, sample_project):
        fid = _collected(db, sample_project)
        res = CliRunner().invoke(
            cli, ["payout", "record", "--freelancer", str(fid),
                  "--amount", "100", "--paid-at", "2026-12-02",
                  "--csv", "-"])
        assert res.exit_code == 0, res.output
        assert res.output == (
            HEADER + "1,1,Ali R.,USD,100.00,2026-12-02,,,recorded\n")

    def test_over_payout_error_writes_no_file(self, db, sample_project,
                                              tmp_path):
        fid = _collected(db, sample_project)
        path = tmp_path / "payout.csv"
        res = CliRunner().invoke(
            cli, ["payout", "record", "--freelancer", str(fid),
                  "--amount", "1000000", "--csv", str(path)])
        assert res.exit_code != 0
        assert "exceeds" in res.output
        assert not path.exists()
        assert db.paid_out_cents(fid, "USD") == 0

    def test_unknown_freelancer_error_writes_no_file(self, db, tmp_path):
        path = tmp_path / "payout.csv"
        res = CliRunner().invoke(
            cli, ["payout", "record", "--freelancer", "999",
                  "--amount", "10", "--csv", str(path)])
        assert res.exit_code != 0
        assert "no freelancer #999" in res.output
        assert not path.exists()
