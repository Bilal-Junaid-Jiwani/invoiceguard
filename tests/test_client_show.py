"""`client show` (0.61.0): one client in full from the CLI.

`freelancer show` and `invoice show` existed, but a client was
one line in `client list` — checking what one client owed, which
projects/invoices stood where, and what dunning policy applied
meant cross-referencing `invoice list`, `invoice report`, and the
list marker. `client show ID` is the client-side mirror: contact,
effective dunning policy, per-currency totals with late fees,
projects, and invoices, projected with `--as-of`. Read-only.
"""

import pytest
from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import client_summary


def _invoice(db, project, cents=100_000, status="sent",
             due_date="2026-11-01", currency="USD"):
    return db.add_invoice(project["id"], "deposit", cents, currency,
                          status=status, due_date=due_date)


class TestClientShow:
    def test_full_view_partial_payment(self, db, sample_client,
                                       sample_project):
        db.set_client_phone(sample_client["id"], "+15551234567")
        iid = _invoice(db, sample_project)
        db.record_payment(iid, 40_000, method="bank",
                          paid_at="2026-11-05T10:00:00")
        res = CliRunner().invoke(
            cli, ["client", "show", str(sample_client["id"]),
                  "--as-of", "2026-11-11"])
        assert res.exit_code == 0, res.output
        out = res.output
        assert f"client #{sample_client['id']}: Acme Corp" in out
        assert "email:   billing@acme.test" in out
        assert "phone:   +15551234567" in out
        assert "dunning: day1=1, day7=7, day15=15 " \
               "(global defaults)" in out
        assert "USD: billed $1,000.00, collected $400.00, " \
               "outstanding $600.00 (1 invoice, 1 open, 1 overdue), " \
               "late fees $0.00 accrued as of 2026-11-11, " \
               "total due $600.00" in out
        assert f"#{sample_project['id']} Website redesign — " \
               "$2,000.00, contract not acknowledged" in out
        assert f"#{iid} deposit partially-paid $1,000.00 " \
               "collected $400.00 outstanding $600.00 " \
               "due 2026-11-01 (10 days overdue)  " \
               "Website redesign" in out

    def test_custom_policy_and_missing_contact(self, db):
        cid = db.add_client("No Contact Ltd")
        db.set_client_dunning_policy(cid, day7=0)
        res = CliRunner().invoke(cli, ["client", "show", str(cid)])
        assert res.exit_code == 0, res.output
        assert "email:   (none)" in res.output
        assert "phone:   (none)" in res.output
        assert "dunning: day1=1, day7=off, day15=15 " \
               "(custom: day7)" in res.output
        assert "(no billable invoices)" in res.output
        assert "projects:\n    none" in res.output
        assert "invoices:\n    none" in res.output

    def test_drafts_and_voids_listed_but_not_totalled(
            self, db, sample_client, sample_project):
        _invoice(db, sample_project, status="draft")
        _invoice(db, sample_project, status="void")
        _invoice(db, sample_project, cents=50_000, status="paid",
                 due_date="2026-12-20")
        res = CliRunner().invoke(
            cli, ["client", "show", str(sample_client["id"]),
                  "--as-of", "2026-12-13"])
        assert res.exit_code == 0, res.output
        # Only the paid $500 invoice is billable.
        assert "USD: billed $500.00, collected $500.00, " \
               "outstanding $0.00 (1 invoice, 0 open, 0 overdue)" \
               in res.output
        assert "deposit draft" in res.output
        assert "deposit void" in res.output
        assert "deposit paid" in res.output

    def test_multi_currency_never_mixed(self, db, sample_client,
                                        sample_project):
        _invoice(db, sample_project)
        _invoice(db, sample_project, cents=20_000, currency="EUR")
        summary = client_summary(db, sample_client["id"],
                                 as_of="2026-11-11")
        assert [r["currency"] for r in summary["currencies"]] == \
            ["EUR", "USD"]
        eur, usd = summary["currencies"]
        assert eur["billed_cents"] == 20_000
        assert usd["billed_cents"] == 100_000
        assert usd["overdue_count"] == 1

    def test_late_fees_agree_with_invoice_math(
            self, db, sample_client, sample_project):
        # Same fixture as the invoice-show late-fee test: due
        # 2026-09-01, 15 grace days, two full monthly periods at
        # 1.5% on $1,000 compounding = $30.23 by 2026-11-17.
        _invoice(db, sample_project, due_date="2026-09-01")
        res = CliRunner().invoke(
            cli, ["client", "show", str(sample_client["id"]),
                  "--as-of", "2026-11-17"])
        assert res.exit_code == 0, res.output
        assert "late fees $30.23 accrued as of 2026-11-17, " \
               "total due $1,030.23" in res.output

    def test_unknown_client_and_bad_as_of(self, db, sample_client):
        r = CliRunner()
        res = r.invoke(cli, ["client", "show", "999"])
        assert res.exit_code != 0
        assert "no client #999" in res.output
        res = r.invoke(cli, ["client", "show",
                             str(sample_client["id"]),
                             "--as-of", "not-a-date"])
        assert res.exit_code != 0
        assert "bad --as-of date" in res.output
        with pytest.raises(ValueError, match="no client #999"):
            client_summary(db, 999)

    def test_other_clients_invoices_excluded(self, db, sample_client,
                                             sample_project):
        other = db.add_client("Other Co", "other@test")
        _invoice(db, sample_project)
        summary = client_summary(db, other, as_of="2026-11-11")
        assert summary["projects"] == []
        assert summary["invoices"] == []
        assert summary["currencies"] == []
