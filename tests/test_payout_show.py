"""`payout show` (0.63.0): one payout in full from the CLI.

`freelancer show`, `invoice show`, `client show`, and `project
show` existed, but a payout was still one line in `payout list`:
checking where one payout sat in the freelancer's ledger, what was
collected behind it, and what was still due meant cross-referencing
`freelancer show` and `agency summary`. `payout show ID` is the
payout-side mirror: amount/method/note, freelancer with split and
schedule, ledger position, per-currency earnings with the split
share, and payout timing, projected with `--as-of`. Read-only.
"""

import pytest
from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import payout_summary


def _collected(db, sample_project, fid, cents=100_000, paid=80_000,
               currency="USD"):
    iid = db.add_invoice(sample_project["id"], "milestone", cents,
                         currency, status="sent",
                         due_date="2026-11-01")
    db.assign_invoice_freelancer(iid, fid)
    if paid:
        db.record_payment(iid, paid, method="bank",
                          paid_at="2026-11-03T10:00:00")
    return iid


class TestPayoutShow:
    def test_full_view_middle_of_ledger(self, db, sample_project):
        fid = db.add_freelancer("Ali R.", "ali@example.test",
                                split_pct=70.0,
                                payout_cadence="monthly",
                                payout_day=1)
        _collected(db, sample_project, fid)
        db.record_payout(fid, 10_000, paid_at="2026-11-05",
                         method="bank", note="first")
        mid = db.record_payout(fid, 25_000, paid_at="2026-11-20",
                               method="bank transfer",
                               note="Nov share")
        db.record_payout(fid, 5_000, paid_at="2026-12-01",
                         method="bank")
        res = CliRunner().invoke(
            cli, ["payout", "show", str(mid["id"]),
                  "--as-of", "2026-12-16"])
        assert res.exit_code == 0, res.output
        out = res.output
        assert f"payout #{mid['id']}: $250.00 to Ali R. " \
               f"(#{fid})" in out
        assert "paid: 2026-11-20 via bank transfer" in out
        assert "note: Nov share" in out
        assert "freelancer: Ali R. <ali@example.test>; " \
               "split 70%; schedule monthly on day 1" in out
        assert "ledger: payout 2 of 3 in USD for this " \
               "freelancer; $100.00 paid out before it, " \
               "$350.00 including it, $400.00 paid out " \
               "in total" in out
        assert "USD: billed $1,000.00, collected $800.00, " \
               "outstanding $200.00, paid out $400.00, " \
               "still owed $400.00" in out
        assert "split share: expected $560.00 of collected, " \
               "still due to freelancer $160.00" in out
        assert "payout timing: upcoming (next payout " \
               "2027-01-01) as of 2026-12-16" in out

    def test_no_split_method_note_or_schedule(self, db,
                                              sample_project):
        fid = db.add_freelancer("Bee")
        _collected(db, sample_project, fid, paid=50_000)
        pay = db.record_payout(fid, 20_000, paid_at="2026-11-10")
        res = CliRunner().invoke(
            cli, ["payout", "show", str(pay["id"]),
                  "--as-of", "2026-11-15"])
        assert res.exit_code == 0, res.output
        out = res.output
        assert "paid: 2026-11-10 via (none)" in out
        assert "note: (none)" in out
        assert "freelancer: Bee <(no email)>; no split set; " \
               "schedule no schedule set" in out
        assert "ledger: payout 1 of 1 in USD" in out
        assert "split share:" not in out
        assert "payout timing: no schedule as of " \
               "2026-11-15" in out

    def test_other_currency_never_mixed(self, db, sample_project):
        fid = db.add_freelancer("Ali R.", split_pct=50.0)
        _collected(db, sample_project, fid)
        _collected(db, sample_project, fid, cents=60_000,
                   paid=60_000, currency="EUR")
        usd = db.record_payout(fid, 30_000, currency="USD",
                               paid_at="2026-11-10")
        db.record_payout(fid, 10_000, currency="EUR",
                         paid_at="2026-11-11")
        summary = payout_summary(db, usd["id"],
                                 as_of="2026-11-15")
        assert summary["ledger_count"] == 1
        assert summary["paid_out_total_cents"] == 30_000
        assert summary["earnings"]["currency"] == "USD"
        assert summary["earnings"]["collected_cents"] == 80_000
        assert summary["earnings"]["paid_out_cents"] == 30_000
        res = CliRunner().invoke(
            cli, ["payout", "show", str(usd["id"]),
                  "--as-of", "2026-11-15"])
        assert res.exit_code == 0, res.output
        assert "EUR" not in res.output

    def test_invoice_voided_after_payout_still_resolves(
            self, db, sample_project):
        fid = db.add_freelancer("Ali R.", split_pct=70.0)
        iid = _collected(db, sample_project, fid, paid=50_000)
        pay = db.record_payout(fid, 20_000, paid_at="2026-11-10")
        db.update_invoice(iid, status="void")
        res = CliRunner().invoke(
            cli, ["payout", "show", str(pay["id"]),
                  "--as-of", "2026-11-15"])
        assert res.exit_code == 0, res.output
        out = res.output
        assert "USD: billed $0.00, collected $0.00, " \
               "outstanding $0.00, paid out $200.00, " \
               "still owed $-200.00" in out
        assert "payout timing: n/a (no billable invoices " \
               "in USD) as of 2026-11-15" in out

    def test_unknown_payout_and_bad_as_of(self, db):
        res = CliRunner().invoke(cli, ["payout", "show", "999"])
        assert res.exit_code != 0
        assert "no payout #999" in res.output
        with pytest.raises(ValueError, match="no payout #999"):
            payout_summary(db, 999)
        res = CliRunner().invoke(
            cli, ["payout", "show", "1", "--as-of", "not-a-date"])
        assert res.exit_code != 0
        assert "bad --as-of date" in res.output
