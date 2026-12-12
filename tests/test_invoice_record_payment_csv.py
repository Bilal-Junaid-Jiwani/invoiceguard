"""`invoice record-payment --csv` / `invoice mark-paid --csv`
(0.59.0): CSV export for the manual payments.

Slice #51 put a CSV export on `payout record` and claimed every
command that records money was now a spreadsheet — but that was
only the money going out. The two commands that record money
coming in still printed one text line only. `--csv PATH` writes
the same recorded payment as a spreadsheet: one row with the
payment id, the invoice, the client, the currency, the amount,
the paid date, the method, the note, the status the payment left
behind, the outstanding balance after it, and the outcome
(`recorded`).
"""

import csv
import io

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import (RECORDED_PAYMENT_CSV_COLUMNS,
                                  recorded_payment_csv)

HEADER = ("payment_id,invoice_id,client,currency,amount,paid_date,"
          "method,note,status,outstanding,outcome\n")


def _rows(text):
    return list(csv.reader(io.StringIO(text)))


def _invoice(db, project, amount_cents=100_000):
    return db.add_invoice(project["id"], "deposit", amount_cents,
                          "USD", status="sent")


class TestRecordedPaymentCsvLibrary:
    def test_header_and_row(self):
        payment = {"id": 7, "invoice_id": 3, "amount_cents": 25_050,
                   "method": "bank", "note": "check #1",
                   "paid_at": "2026-12-12T09:30:00+00:00"}
        text = recorded_payment_csv(
            payment, "Acme Corp", "USD", status="partially-paid",
            outstanding_cents=74_950)
        assert text == (HEADER + "7,3,Acme Corp,USD,250.50,"
                        "2026-12-12,bank,check #1,partially-paid,"
                        "749.50,recorded\n")
        assert _rows(text)[0] == RECORDED_PAYMENT_CSV_COLUMNS

    def test_unset_cells_empty(self):
        payment = {"id": 1, "invoice_id": 1, "amount_cents": 10_000,
                   "method": None, "note": None,
                   "paid_at": "2026-12-12T00:00:00+00:00"}
        row = _rows(recorded_payment_csv(payment))[1]
        assert row == ["1", "1", "", "", "100.00", "2026-12-12",
                       "", "", "", "", "recorded"]

    def test_formula_injection_neutralized(self):
        payment = {"id": 1, "invoice_id": 1, "amount_cents": 100,
                   "method": "=cmd", "note": "@evil",
                   "paid_at": "2026-12-12T00:00:00+00:00"}
        row = _rows(recorded_payment_csv(payment, "=2+5", "USD"))[1]
        assert row[2] == "'=2+5"
        assert row[6] == "'=cmd"
        assert row[7] == "'@evil"


class TestRecordPaymentCsvCLI:
    def test_csv_file_partial(self, db, sample_project, tmp_path):
        iid = _invoice(db, sample_project)
        path = tmp_path / "payment.csv"
        res = CliRunner().invoke(
            cli, ["invoice", "record-payment", str(iid),
                  "--amount", "250.50", "--method", "bank",
                  "--note", "check #1", "--csv", str(path)])
        assert res.exit_code == 0, res.output
        assert "still outstanding" in res.output
        assert f"wrote invoice record-payment CSV: {path} (1 row)" \
            in res.output
        paid_date = db.payments(iid)[0]["paid_at"][:10]
        assert path.read_text() == (
            HEADER + f"1,{iid},Acme Corp,USD,250.50,{paid_date},"
                     "bank,check #1,partially-paid,749.50,"
                     "recorded\n")
        assert db.outstanding_cents(iid) == 74_950

    def test_csv_stdout_replaces_text_full_payment(
            self, db, sample_project):
        iid = _invoice(db, sample_project)
        res = CliRunner().invoke(
            cli, ["invoice", "record-payment", str(iid),
                  "--amount", "1000", "--csv", "-"])
        assert res.exit_code == 0, res.output
        paid_date = db.payments(iid)[0]["paid_at"][:10]
        assert res.output == (
            HEADER + f"1,{iid},Acme Corp,USD,1000.00,{paid_date},"
                     "manual,,paid,0.00,recorded\n")

    def test_overpayment_error_writes_no_file(
            self, db, sample_project, tmp_path):
        iid = _invoice(db, sample_project)
        path = tmp_path / "payment.csv"
        res = CliRunner().invoke(
            cli, ["invoice", "record-payment", str(iid),
                  "--amount", "1000000", "--csv", str(path)])
        assert res.exit_code != 0
        assert "exceeds" in res.output
        assert not path.exists()
        assert db.payments(iid) == []

    def test_unknown_invoice_error_writes_no_file(self, db, tmp_path):
        path = tmp_path / "payment.csv"
        res = CliRunner().invoke(
            cli, ["invoice", "record-payment", "999",
                  "--amount", "10", "--csv", str(path)])
        assert res.exit_code != 0
        assert "no invoice #999" in res.output
        assert not path.exists()


class TestMarkPaidCsvCLI:
    def test_csv_file(self, db, sample_project, tmp_path):
        iid = _invoice(db, sample_project)
        db.record_payment(iid, 40_000, method="bank")
        path = tmp_path / "payment.csv"
        res = CliRunner().invoke(
            cli, ["invoice", "mark-paid", str(iid),
                  "--csv", str(path)])
        assert res.exit_code == 0, res.output
        assert f"invoice #{iid} marked paid" in res.output
        assert f"wrote invoice mark-paid CSV: {path} (1 row)" \
            in res.output
        paid_date = db.payments(iid)[-1]["paid_at"][:10]
        assert path.read_text() == (
            HEADER + f"2,{iid},Acme Corp,USD,600.00,{paid_date},"
                     "manual,,paid,0.00,recorded\n")
        assert db.get_invoice(iid)["status"] == "paid"

    def test_csv_stdout_replaces_text(self, db, sample_project):
        iid = _invoice(db, sample_project)
        res = CliRunner().invoke(
            cli, ["invoice", "mark-paid", str(iid), "--csv", "-"])
        assert res.exit_code == 0, res.output
        paid_date = db.payments(iid)[0]["paid_at"][:10]
        assert res.output == (
            HEADER + f"1,{iid},Acme Corp,USD,1000.00,{paid_date},"
                     "manual,,paid,0.00,recorded\n")

    def test_already_paid_error_writes_no_file(
            self, db, sample_project, tmp_path):
        iid = _invoice(db, sample_project)
        db.record_payment(iid, 100_000, method="bank")
        path = tmp_path / "payment.csv"
        res = CliRunner().invoke(
            cli, ["invoice", "mark-paid", str(iid),
                  "--csv", str(path)])
        assert res.exit_code != 0
        assert "already paid" in res.output
        assert not path.exists()
        assert len(db.payments(iid)) == 1
