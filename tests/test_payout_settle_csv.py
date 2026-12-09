"""`payout settle [--csv]` (0.56.0): CSV export for the settle runs.

Agency-mode slice #49: the settle commands (`payout settle` /
`settle-due` / `settle-overdue`) were the last commands that print
facts — what was recorded, what would be recorded, what was skipped —
with no spreadsheet form, so an operator wiring up cron had no audit
artifact of the pay run beyond the terminal scrollback. `--csv PATH`
writes the same run as a spreadsheet: one row per suggestion the run
considered, in the same order the text lines print them, with the
freelancer, the currency, the settled amount, the recorded payout's
id, paid date, and method (empty on a dry run), the outcome
(settled / would settle / skipped), the pay-run date the row settles
(the next payout date for `settle-due`, the missed payout date for
`settle-overdue`, empty for `settle`), and the skip reason in the note
column. It composes with `--dry-run`, so the preview is archivable
exactly like the live run.
"""

import csv
import io
from datetime import date

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import (
    SETTLE_PAYOUTS_CSV_COLUMNS,
    settle_payouts_csv,
)

HEADER = ("freelancer_id,freelancer,currency,amount,payout_id,paid_date,"
          "method,outcome,pay_run_date,note\n")


def _rows(text):
    return list(csv.reader(io.StringIO(text)))


def _invoice(db, project, cents, status, freelancer_id=None,
             currency="USD"):
    iid = db.add_invoice(project["id"], "final", cents, currency,
                         status=status, due_date="2026-01-01")
    if freelancer_id is not None:
        db.assign_invoice_freelancer(iid, freelancer_id)
    return iid


def _settleable_freelancer(db, project, name="Ali R.", split_pct=70.0,
                           paid_cents=90_000, payout_cents=25_000,
                           currency="USD", **kwargs):
    """Freelancer with one attributed invoice, `paid_cents` collected
    and `payout_cents` already paid out — still due 380.00 at a 70%
    split on 90_000 collected."""
    fid = db.add_freelancer(name, split_pct=split_pct, **kwargs)
    iid = _invoice(db, project, 100_000, "sent", fid, currency=currency)
    db.record_payment(iid, paid_cents, method="bank")
    if payout_cents:
        db.record_payout(fid, payout_cents, currency)
    return fid


def _due_freelancer(db, project, name="Ali R.", split_pct=70.0,
                    paid_cents=90_000, payout_cents=25_000,
                    cadence="weekly", day=3, currency="USD"):
    """Freelancer with a payout schedule: weekly Wednesday is due
    2026-10-28, still due 380.00 at a 70% split on 90_000 collected."""
    return _settleable_freelancer(
        db, project, name=name, split_pct=split_pct,
        paid_cents=paid_cents, payout_cents=payout_cents,
        currency=currency, payout_cadence=cadence, payout_day=day)


def _overdue_freelancer(db, project, name="Ali R.", split_pct=70.0,
                        paid_cents=90_000, payout_cents=25_000,
                        cadence="weekly", day=5, currency="USD"):
    """Freelancer with a payout schedule: weekly Friday missed
    2026-10-23 as of 2026-10-28, still due 380.00. The prior payout
    predates the missed run, or `payout_overdue` correctly excludes
    the row as already paid."""
    fid = db.add_freelancer(name, split_pct=split_pct,
                            payout_cadence=cadence, payout_day=day)
    iid = _invoice(db, project, 100_000, "sent", fid, currency=currency)
    db.record_payment(iid, paid_cents, method="bank")
    if payout_cents:
        db.record_payout(fid, payout_cents, currency,
                         paid_at="2026-10-20")
    return fid


def _result(fid, name="Ali R.", currency="USD", amount_cents=38_000,
           payout_id=None, paid_date=None, method=None, skipped=None,
           pay_run_date=""):
    return {
        "freelancer_id": fid, "freelancer_name": name,
        "currency": currency, "amount_cents": amount_cents,
        "payout_id": payout_id, "paid_date": paid_date,
        "method": method, "skipped": skipped,
        "pay_run_date": pay_run_date,
    }


class TestSettlePayoutsCsvLibrary:
    def test_settled_row(self, db, sample_project):
        fid = _settleable_freelancer(db, sample_project)
        rows = _rows(settle_payouts_csv([
            _result(fid, payout_id=2, paid_date="2026-10-28",
                    method="bank transfer"),
        ]))
        assert rows[0] == SETTLE_PAYOUTS_CSV_COLUMNS
        assert rows[1] == ["1", "Ali R.", "USD", "380.00", "2",
                           "2026-10-28", "bank transfer", "settled",
                           "", ""]

    def test_dry_run_row_is_would_settle(self, db, sample_project):
        fid = _settleable_freelancer(db, sample_project)
        rows = _rows(settle_payouts_csv([_result(fid)], dry_run=True))
        assert rows[1][2] == "USD"
        assert rows[1][3] == "380.00"
        assert rows[1][4] == "" and rows[1][5] == ""
        assert rows[1][6] == "" and rows[1][7] == "would settle"
        assert rows[1][8] == "" and rows[1][9] == ""

    def test_skipped_row(self, db, sample_project):
        fid = _settleable_freelancer(db, sample_project, name="Sana K.",
                                     split_pct=None)
        rows = _rows(settle_payouts_csv([
            _result(fid, name="Sana K.", amount_cents=None,
                    skipped="no split set"),
        ]))
        assert rows[1][3] == ""  # no amount: nothing to settle
        assert rows[1][4] == "" and rows[1][5] == ""
        assert rows[1][7] == "skipped"
        assert rows[1][9] == "no split set"

    def test_pay_run_date(self, db, sample_project):
        fid = _due_freelancer(db, sample_project)
        rows = _rows(settle_payouts_csv([
            _result(fid, payout_id=2, paid_date="2026-10-28",
                    pay_run_date="2026-10-28"),
        ]))
        assert rows[1][8] == "2026-10-28"  # settle-due: next payout date
        rows = _rows(settle_payouts_csv([
            _result(fid, payout_id=2, paid_date="2026-10-28",
                    pay_run_date="2026-10-23"),
        ]))
        assert rows[1][8] == "2026-10-23"  # settle-overdue: missed date

    def test_formula_injection_neutralized(self):
        rows = _rows(settle_payouts_csv([
            _result(1, name="=2+5", payout_id=2,
                    paid_date="2026-10-28", method="=cmd"),
        ]))
        assert rows[1][1] == "'=2+5"
        assert rows[1][6] == "'=cmd"

    def test_empty_run_is_header_only(self):
        assert settle_payouts_csv([]) == HEADER
        assert settle_payouts_csv([], dry_run=True) == HEADER


class TestSettleCsvCli:
    def test_settle_file_mode(self, db, sample_project, tmp_path):
        fid = _settleable_freelancer(db, sample_project)
        csv_path = tmp_path / "settle.csv"
        out = CliRunner().invoke(cli, ["payout", "settle",
                                       "--csv", str(csv_path),
                                       "--paid-at", "2026-10-28",
                                       "--method", "bank transfer"])
        assert out.exit_code == 0, out.output
        assert "settled payout #" in out.output
        assert f"wrote payout settle CSV: {csv_path} (1 rows)" in out.output
        assert db.paid_out_cents(fid, "USD") == 63_000
        rows = _rows(csv_path.read_text(encoding="utf-8"))
        assert rows[0] == SETTLE_PAYOUTS_CSV_COLUMNS
        assert rows[1][0] == str(fid)
        assert rows[1][3] == "380.00"
        settled = [p for p in db.list_payouts(fid)
                   if p["amount_cents"] == 38_000][0]
        assert rows[1][4] == str(settled["id"])
        assert rows[1][5] == "2026-10-28"
        assert rows[1][6] == "bank transfer"
        assert rows[1][7] == "settled"
        assert rows[1][8] == "" and rows[1][9] == ""

    def test_settle_stdout_mode_still_records(self, db, sample_project):
        fid = _settleable_freelancer(db, sample_project)
        out = CliRunner().invoke(cli, ["payout", "settle",
                                       "--csv", "-",
                                       "--paid-at", "2026-10-28"])
        assert out.exit_code == 0, out.output
        assert "settled payout #" not in out.output  # CSV replaces text
        rows = _rows(out.output)
        assert rows[0] == SETTLE_PAYOUTS_CSV_COLUMNS
        assert rows[1][7] == "settled"
        assert db.paid_out_cents(fid, "USD") == 63_000  # still recorded

    def test_settle_dry_run_csv(self, db, sample_project, tmp_path):
        fid = _settleable_freelancer(db, sample_project)
        csv_path = tmp_path / "dry.csv"
        out = CliRunner().invoke(cli, ["payout", "settle",
                                       "--csv", str(csv_path),
                                       "--dry-run"])
        assert out.exit_code == 0, out.output
        assert "would settle" in out.output
        assert "nothing written" in out.output
        assert db.paid_out_cents(fid, "USD") == 25_000  # nothing recorded
        rows = _rows(csv_path.read_text(encoding="utf-8"))
        assert rows[1][7] == "would settle"
        assert rows[1][4] == "" and rows[1][5] == ""

    def test_settle_skipped_row_in_csv(self, db, sample_project, tmp_path):
        _settleable_freelancer(db, sample_project)
        _settleable_freelancer(db, sample_project, name="Sana K.",
                               split_pct=None)
        csv_path = tmp_path / "mixed.csv"
        out = CliRunner().invoke(cli, ["payout", "settle",
                                       "--csv", str(csv_path),
                                       "--paid-at", "2026-10-28"])
        assert out.exit_code == 0, out.output
        assert "settled 1 payout(s); skipped 1" in out.output
        rows = _rows(csv_path.read_text(encoding="utf-8"))
        assert len(rows) == 3  # header + settled + skipped
        by_name = {r[1]: r for r in rows[1:]}
        assert by_name["Ali R."][7] == "settled"
        assert by_name["Sana K."][3] == "" and by_name["Sana K."][7] == "skipped"
        assert by_name["Sana K."][9] == "no split set"

    def test_settle_due_csv(self, db, sample_project, tmp_path):
        _due_freelancer(db, sample_project)
        _due_freelancer(db, sample_project, name="Sana K.",
                        split_pct=None)
        csv_path = tmp_path / "due.csv"
        out = CliRunner().invoke(cli, ["payout", "settle-due",
                                       "--as-of", "2026-10-28",
                                       "--csv", str(csv_path),
                                       "--paid-at", "2026-10-28"])
        assert out.exit_code == 0, out.output
        assert f"wrote payout settle-due CSV: {csv_path} (2 rows)" in out.output
        rows = _rows(csv_path.read_text(encoding="utf-8"))
        # Pay-run rows sort by amount (the no-split row's still-held
        # balance is larger), so find each row by name, not position.
        by_name = {r[1]: r for r in rows[1:]}
        assert by_name["Ali R."][7] == "settled"
        assert by_name["Ali R."][8] == "2026-10-28"  # the pay-run date
        assert by_name["Sana K."][7] == "skipped"
        assert by_name["Sana K."][8] == "2026-10-28"  # skipped row keeps its run date
        assert by_name["Sana K."][9] == "no split set"

    def test_settle_due_stdout_mode(self, db, sample_project):
        _due_freelancer(db, sample_project)
        out = CliRunner().invoke(cli, ["payout", "settle-due",
                                       "--as-of", "2026-10-28",
                                       "--csv", "-",
                                       "--paid-at", "2026-10-28"])
        assert out.exit_code == 0, out.output
        assert "settled payout #" not in out.output
        rows = _rows(out.output)
        assert rows[1][7] == "settled"
        assert rows[1][8] == "2026-10-28"

    def test_settle_overdue_csv(self, db, sample_project, tmp_path):
        _overdue_freelancer(db, sample_project)
        csv_path = tmp_path / "overdue.csv"
        out = CliRunner().invoke(cli, ["payout", "settle-overdue",
                                       "--as-of", "2026-10-28",
                                       "--csv", str(csv_path),
                                       "--paid-at", "2026-10-28"])
        assert out.exit_code == 0, out.output
        assert f"wrote payout settle-overdue CSV: {csv_path} (1 rows)" in out.output
        rows = _rows(csv_path.read_text(encoding="utf-8"))
        assert rows[1][7] == "settled"
        assert rows[1][8] == "2026-10-23"  # the missed pay-run date

    def test_empty_run_is_header_only(self, db, sample_project, tmp_path):
        csv_path = tmp_path / "empty.csv"
        out = CliRunner().invoke(cli, ["payout", "settle",
                                       "--csv", str(csv_path)])
        assert out.exit_code == 0, out.output
        assert "no payouts to settle" in out.output
        assert csv_path.read_text(encoding="utf-8") == HEADER

    def test_empty_roster_settle_due_is_header_only(self, db, tmp_path):
        csv_path = tmp_path / "roster.csv"
        out = CliRunner().invoke(cli, ["payout", "settle-due",
                                       "--csv", str(csv_path)])
        assert out.exit_code == 0, out.output
        assert "no freelancers on the roster" in out.output
        assert csv_path.read_text(encoding="utf-8") == HEADER

    def test_today_is_used_when_no_paid_at(self, db, sample_project,
                                           tmp_path):
        _settleable_freelancer(db, sample_project)
        csv_path = tmp_path / "today.csv"
        out = CliRunner().invoke(cli, ["payout", "settle",
                                       "--csv", str(csv_path)])
        assert out.exit_code == 0, out.output
        rows = _rows(csv_path.read_text(encoding="utf-8"))
        assert rows[1][5] == date.today().isoformat()
