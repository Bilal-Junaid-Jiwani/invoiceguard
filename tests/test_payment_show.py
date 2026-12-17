"""`payment show` (0.64.0): one payment in full from the CLI.

`freelancer show`, `invoice show`, `client show`, `project show`,
and `payout show` existed, but a payment — the money-in mirror of
a payout — was still one line in the `invoice show` ledger:
checking where one payment sat in the invoice's ledger, what it
left outstanding, and whether it landed late meant cross-referencing
`invoice show` and `invoice late-fees`. `payment show ID` is the
payment-side mirror: amount/method/note, client/project/freelancer
with payout timing, paid-vs-due, ledger position with outstanding
before/after/now, and accrued late fees, projected with `--as-of`.
Read-only.
"""

import pytest
from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.late_fees import late_fee_summary
from invoiceguard.reports import payment_summary


def _pay(db, iid, cents, paid_at, **kw):
    db.record_payment(iid, cents, paid_at=paid_at, **kw)
    return max(db.payments(iid), key=lambda p: p["id"])["id"]


class TestPaymentShow:
    def test_full_view_middle_of_ledger(self, db, sample_project):
        fid = db.add_freelancer("Ali R.", "ali@example.test",
                                split_pct=70.0,
                                payout_cadence="monthly",
                                payout_day=1)
        iid = db.add_invoice(sample_project["id"], "milestone",
                             100_000, "USD", status="sent",
                             due_date="2026-11-01")
        db.assign_invoice_freelancer(iid, fid)
        _pay(db, iid, 20_000, "2026-10-25T10:00:00", method="bank")
        mid = _pay(db, iid, 30_000, "2026-11-20T10:00:00",
                   method="card", note="second instalment")
        _pay(db, iid, 10_000, "2026-12-01T10:00:00", method="bank")
        res = CliRunner().invoke(
            cli, ["payment", "show", str(mid),
                  "--as-of", "2026-12-16"])
        assert res.exit_code == 0, res.output
        out = res.output
        assert f"payment #{mid}: $300.00 from Acme Corp on " \
               f"invoice #{iid} (milestone)" in out
        assert "paid: 2026-11-20 via card" in out
        assert "note: second instalment" in out
        assert "client: Acme Corp <billing@acme.test>; " \
               "project Website redesign" in out
        # No payout recorded since the Dec 1 run: overdue.
        assert "freelancer: Ali R.  payout overdue " \
               "(missed 2026-12-01)" in out
        assert f"invoice: #{iid} partially-paid, " \
               "due 2026-11-01 (paid 19 days late)" in out
        assert "ledger: payment 2 of 3 on this invoice; " \
               "$200.00 collected before it, $500.00 including " \
               "it, $600.00 collected in total" in out
        assert "outstanding: $800.00 before it, $500.00 after " \
               "it, $400.00 now" in out
        assert "USD: amount $1,000.00, paid $600.00, " \
               "outstanding $400.00" in out
        assert "late fees: $0.00 accrued as of 2026-12-16 " \
               "(total due $400.00)" in out

    def test_unassigned_no_note_no_email_paid_early(
            self, db):
        cid = db.add_client("No Mail Co")
        pid = db.add_project(cid, "Logo", 50_000, "USD",
                             50.0, 1.5, 15, "contract")
        iid = db.add_invoice(pid, "final", 50_000, "USD",
                             status="sent", due_date="2026-11-10")
        pay = _pay(db, iid, 50_000, "2026-11-09T09:00:00")
        res = CliRunner().invoke(
            cli, ["payment", "show", str(pay),
                  "--as-of", "2026-11-15"])
        assert res.exit_code == 0, res.output
        out = res.output
        assert "note: (none)" in out
        assert "client: No Mail Co <(no email)>; project Logo" \
            in out
        assert "freelancer: unassigned" in out
        assert f"invoice: #{iid} paid, due 2026-11-10 " \
               "(paid 1 day early)" in out
        assert "ledger: payment 1 of 1 on this invoice" in out
        assert "outstanding: $500.00 before it, $0.00 after " \
               "it, $0.00 now" in out

    def test_no_due_date_and_other_invoice_excluded(
            self, db, sample_project):
        iid = db.add_invoice(sample_project["id"], "deposit",
                             40_000, "USD", status="sent")
        other = db.add_invoice(sample_project["id"], "final",
                               60_000, "USD", status="sent",
                               due_date="2026-11-01")
        pay = _pay(db, iid, 15_000, "2026-11-05T10:00:00",
                   method="bank")
        _pay(db, other, 60_000, "2026-11-06T10:00:00",
             method="bank")
        summary = payment_summary(db, pay, as_of="2026-11-15")
        assert summary["ledger_count"] == 1
        assert summary["collected_total_cents"] == 15_000
        assert summary["days_vs_due"] is None
        assert summary["timing"]["payout_status"] is None
        res = CliRunner().invoke(
            cli, ["payment", "show", str(pay),
                  "--as-of", "2026-11-15"])
        assert res.exit_code == 0, res.output
        assert f"invoice: #{iid} partially-paid, no due date" \
            in res.output

    def test_late_fees_agree_with_calculator(
            self, db, sample_project):
        iid = db.add_invoice(sample_project["id"], "milestone",
                             100_000, "USD", status="sent",
                             due_date="2026-08-01")
        pay = _pay(db, iid, 10_000, "2026-08-01T10:00:00",
                   method="bank")
        summary = payment_summary(db, pay, as_of="2026-12-16")
        expected = late_fee_summary(db.invoice_full(iid),
                                    as_of="2026-12-16")
        assert summary["days_vs_due"] == 0
        assert summary["late_fees"] == expected
        assert expected["fees_cents"] > 0
        res = CliRunner().invoke(
            cli, ["payment", "show", str(pay),
                  "--as-of", "2026-12-16"])
        assert res.exit_code == 0, res.output
        assert "(paid on the due date)" in res.output
        assert f"late fees: ${expected['fees_cents'] / 100:,.2f} " \
               "accrued as of 2026-12-16" in res.output

    def test_invoice_voided_after_payment_still_resolves(
            self, db, sample_project):
        fid = db.add_freelancer("Ali R.", split_pct=70.0)
        iid = db.add_invoice(sample_project["id"], "milestone",
                             100_000, "USD", status="sent",
                             due_date="2026-11-01")
        db.assign_invoice_freelancer(iid, fid)
        pay = _pay(db, iid, 50_000, "2026-11-03T10:00:00",
                   method="bank")
        db.update_invoice(iid, status="void")
        res = CliRunner().invoke(
            cli, ["payment", "show", str(pay),
                  "--as-of", "2026-11-15"])
        assert res.exit_code == 0, res.output
        assert f"invoice: #{iid} void, due 2026-11-01 " \
               "(paid 2 days late)" in res.output
        assert "freelancer: Ali R.\n" in res.output
        assert "payout overdue" not in res.output

    def test_unknown_payment_and_bad_as_of(self, db):
        res = CliRunner().invoke(cli, ["payment", "show", "999"])
        assert res.exit_code != 0
        assert "no payment #999" in res.output
        with pytest.raises(ValueError, match="no payment #999"):
            payment_summary(db, 999)
        res = CliRunner().invoke(
            cli, ["payment", "show", "1", "--as-of", "not-a-date"])
        assert res.exit_code != 0
        assert "bad --as-of date" in res.output
