"""`invoice show` (0.60.0): one invoice in full from the CLI.

The dashboard detail page was the only full view of one invoice —
from the terminal an operator had `invoice list` (one line),
`invoice late-fees` (the accrual only), and `invoice report` (open
invoices only, aggregated). `invoice show ID` is the CLI mirror of
the detail page: client, project, freelancer with payout timing,
amount / paid / outstanding, due date with days overdue, accrued
late fees, the payment ledger, and the escalation + reminder
history, projected with `--as-of`. Read-only.
"""

from click.testing import CliRunner

from invoiceguard.cli import cli


def _invoice(db, project, cents=100_000, status="sent",
             due_date="2026-11-01"):
    return db.add_invoice(project["id"], "deposit", cents, "USD",
                          status=status, due_date=due_date)


class TestInvoiceShow:
    def test_full_view_partial_payment(self, db, sample_project):
        iid = _invoice(db, sample_project)
        db.update_invoice(iid, stripe_url="https://pay.stripe.test/x",
                          sent_at="2026-10-25T09:00:00")
        db.record_payment(iid, 40_000, method="bank", note="check #1",
                          paid_at="2026-11-05T10:00:00")
        db.record_dunning(iid, "day1")
        db.record_message(iid, "whatsapp", "manual", "+15551234567",
                          provider_sid="SM1")
        res = CliRunner().invoke(
            cli, ["invoice", "show", str(iid),
                  "--as-of", "2026-11-11"])
        assert res.exit_code == 0, res.output
        out = res.output
        assert f"invoice #{iid} (deposit) — partially-paid" in out
        assert "client:      Acme Corp <billing@acme.test>" in out
        assert "project:     Website redesign" in out
        assert "freelancer:  unassigned" in out
        assert "amount:      $1,000.00" in out
        assert "paid:        $400.00" in out
        assert "outstanding: $600.00" in out
        assert "due:         2026-11-01 (10 days overdue " \
               "as of 2026-11-11)" in out
        assert "sent:        2026-10-25" in out
        assert "contract:    not acknowledged" in out
        assert "pay link:    https://pay.stripe.test/x" in out
        assert "late fees:   $0.00 accrued as of 2026-11-11 " \
               "(total due $600.00)" in out
        assert "2026-11-05  $400.00  bank  check #1" in out
        assert "Day 1 notice sent" in out
        assert "WhatsApp reminder — Manual sent" in out
        assert "to +15551234567" in out

    def test_no_payments_no_escalation(self, db, sample_project):
        iid = _invoice(db, sample_project, due_date="2026-12-20")
        res = CliRunner().invoke(
            cli, ["invoice", "show", str(iid),
                  "--as-of", "2026-12-13"])
        assert res.exit_code == 0, res.output
        assert "due:         2026-12-20 (due in 7 days " \
               "as of 2026-12-13)" in res.output
        assert "none recorded" in res.output
        assert "none sent" in res.output
        assert "reminders:" not in res.output
        assert "pay link:" not in res.output

    def test_paid_late_and_freelancer_timing(self, db, sample_project):
        fid = db.add_freelancer("Ali R.", split_pct=70.0)
        iid = _invoice(db, sample_project)
        db.assign_invoice_freelancer(iid, fid)
        db.record_payment(iid, 100_000, method="stripe",
                          paid_at="2026-11-20T10:00:00")
        res = CliRunner().invoke(
            cli, ["invoice", "show", str(iid),
                  "--as-of", "2026-11-21"])
        assert res.exit_code == 0, res.output
        assert f"invoice #{iid} (deposit) — paid" in res.output
        # No schedule set: the same timing phrase `invoice list`
        # appends for this freelancer/currency.
        assert "freelancer:  Ali R.  payout no schedule" in res.output
        assert "outstanding: $0.00" in res.output
        assert "due:         2026-11-01 (paid late)" in res.output
        assert "paid in full: 2026-11-20" in res.output

    def test_late_fees_accrued_as_of(self, db, sample_project):
        # Due 2026-09-01, 15 grace days -> accrual from 2026-09-17;
        # by 2026-11-17 two full monthly periods at 1.5% on $1,000
        # compounding: $15.00 + $15.23 = $30.23 (the late-fees view's
        # own math — show must agree with it).
        iid = _invoice(db, sample_project, due_date="2026-09-01")
        res = CliRunner().invoke(
            cli, ["invoice", "show", str(iid),
                  "--as-of", "2026-11-17"])
        assert res.exit_code == 0, res.output
        assert "late fees:   $30.23 accrued as of 2026-11-17 " \
               "(total due $1,030.23)" in res.output

    def test_unknown_invoice_and_bad_as_of(self, db, sample_project):
        r = CliRunner()
        res = r.invoke(cli, ["invoice", "show", "999"])
        assert res.exit_code != 0
        assert "no invoice #999" in res.output
        iid = _invoice(db, sample_project)
        res = r.invoke(cli, ["invoice", "show", str(iid),
                             "--as-of", "not-a-date"])
        assert res.exit_code != 0
        assert "bad --as-of date" in res.output

    def test_dunning_events_library_read(self, db, sample_project):
        iid = _invoice(db, sample_project)
        assert db.dunning_events(iid) == []
        db.record_dunning(iid, "day1")
        db.record_dunning(iid, "day7")
        events = db.dunning_events(iid)
        assert [e["stage"] for e in events] == ["day1", "day7"]
        assert all(e["sent_at"] for e in events)
