"""`project show` (0.62.0): one project in full from the CLI.

`freelancer show`, `invoice show`, and `client show` existed, but a
project was still one line in `project list` plus a contract-only
`project sign-status`: checking the terms, what was billed against
the project value, what was collected, and which invoices stood
where meant cross-referencing `invoice list` and `invoice report`.
`project show ID` is the project-side mirror: client, value with
deposit split, late-fee terms, contract/signature state,
per-currency totals with late fees, not-yet-billed remainder, and
every invoice with its attributed freelancer, projected with
`--as-of`. Read-only.
"""

import pytest
from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import project_summary

FAKE_IMAGE = "data:image/png;base64,iVBORw0KGgo="


def _invoice(db, project, cents=100_000, status="sent",
             due_date="2026-11-01", currency="USD", kind="deposit"):
    return db.add_invoice(project["id"], kind, cents, currency,
                          status=status, due_date=due_date)


class TestProjectShow:
    def test_full_view_partial_payment(self, db, sample_client,
                                       sample_project):
        db.ack_contract(sample_project["id"])
        fid = db.add_freelancer("Ali R.", "ali@example.test")
        iid = _invoice(db, sample_project)
        db.assign_invoice_freelancer(iid, fid)
        db.record_payment(iid, 40_000, method="bank",
                          paid_at="2026-11-05T10:00:00")
        res = CliRunner().invoke(
            cli, ["project", "show", str(sample_project["id"]),
                  "--as-of", "2026-11-11"])
        assert res.exit_code == 0, res.output
        out = res.output
        assert f"project #{sample_project['id']}: " \
               "Website redesign" in out
        assert "client:  Acme Corp <billing@acme.test>" in out
        assert "value:   $2,000.00 (deposit 50% = $1,000.00)" in out
        assert "late fee: 1.5%/mo after 15 days grace" in out
        assert "contract: acknowledged" in out
        assert "signature: no signature request" in out
        assert "USD: billed $1,000.00, collected $400.00, " \
               "outstanding $600.00 (1 invoice, 1 open, " \
               "1 overdue), late fees $0.00 accrued " \
               "as of 2026-11-11, total due $600.00" in out
        assert "not yet billed: $1,000.00" in out
        assert f"#{iid} deposit partially-paid $1,000.00 " \
               "collected $400.00 outstanding $600.00 " \
               "due 2026-11-01 (10 days overdue)  " \
               "freelancer: Ali R." in out

    def test_empty_project_and_missing_email(self, db):
        cid = db.add_client("No Email Ltd")
        pid = db.add_project(cid, "Logo", 50_000, "USD", 50.0,
                             1.5, 15, "contract")
        res = CliRunner().invoke(cli, ["project", "show", str(pid)])
        assert res.exit_code == 0, res.output
        assert "client:  No Email Ltd <(no email)>" in res.output
        assert "contract: not acknowledged; " \
               "signature: no signature request" in res.output
        assert "(no billable invoices)" in res.output
        assert "not yet billed: $500.00" in res.output
        assert "invoices:\n    none" in res.output

    def test_signature_states_without_token_leak(
            self, db, sample_project):
        token = db.create_signature_request(sample_project["id"])
        res = CliRunner().invoke(
            cli, ["project", "show", str(sample_project["id"])])
        assert res.exit_code == 0, res.output
        assert "signature: awaiting signature" in res.output
        assert token not in res.output
        db.sign_contract(token, "Jane Client", FAKE_IMAGE)
        res = CliRunner().invoke(
            cli, ["project", "show", str(sample_project["id"])])
        assert res.exit_code == 0, res.output
        assert "contract: acknowledged" in res.output
        assert "signature: signed by Jane Client" in res.output
        assert token not in res.output
        summary = project_summary(db, sample_project["id"])
        assert "token" not in summary["signature"]
        assert "signature_image" not in summary["signature"]
        assert summary["signature"]["signer_name"] == "Jane Client"
        assert len(summary["signature"]["contract_hash"]) == 64

    def test_drafts_and_voids_listed_but_not_totalled(
            self, db, sample_project):
        _invoice(db, sample_project, status="draft")
        _invoice(db, sample_project, status="void")
        _invoice(db, sample_project, cents=50_000, status="paid",
                 due_date="2026-12-20")
        res = CliRunner().invoke(
            cli, ["project", "show", str(sample_project["id"]),
                  "--as-of", "2026-12-13"])
        assert res.exit_code == 0, res.output
        # Only the paid $500 invoice is billable.
        assert "USD: billed $500.00, collected $500.00, " \
               "outstanding $0.00 (1 invoice, 0 open, 0 overdue)" \
               in res.output
        assert "not yet billed: $1,500.00" in res.output
        assert "deposit draft" in res.output
        assert "deposit void" in res.output
        assert "deposit paid" in res.output

    def test_multi_currency_and_overbilled(self, db, sample_project):
        _invoice(db, sample_project, cents=250_000)
        _invoice(db, sample_project, cents=20_000, currency="EUR",
                 kind="milestone")
        summary = project_summary(db, sample_project["id"],
                                  as_of="2026-11-11")
        assert [r["currency"] for r in summary["currencies"]] == \
            ["EUR", "USD"]
        # EUR never enters the project-value subtraction.
        assert summary["unbilled_cents"] == -50_000
        res = CliRunner().invoke(
            cli, ["project", "show", str(sample_project["id"]),
                  "--as-of", "2026-11-11"])
        assert res.exit_code == 0, res.output
        assert "billed past project value by $500.00" in res.output
        assert "EUR: billed 200.00 EUR" in res.output

    def test_late_fees_agree_with_invoice_math(
            self, db, sample_project):
        # Same fixture as the client-show late-fee test: due
        # 2026-09-01, 15 grace days, two full monthly periods at
        # 1.5% on $1,000 compounding = $30.23 by 2026-11-17.
        _invoice(db, sample_project, due_date="2026-09-01")
        res = CliRunner().invoke(
            cli, ["project", "show", str(sample_project["id"]),
                  "--as-of", "2026-11-17"])
        assert res.exit_code == 0, res.output
        assert "late fees $30.23 accrued as of 2026-11-17, " \
               "total due $1,030.23" in res.output

    def test_unknown_project_and_bad_as_of(self, db, sample_project):
        r = CliRunner()
        res = r.invoke(cli, ["project", "show", "999"])
        assert res.exit_code != 0
        assert "no project #999" in res.output
        res = r.invoke(cli, ["project", "show",
                             str(sample_project["id"]),
                             "--as-of", "not-a-date"])
        assert res.exit_code != 0
        assert "bad --as-of date" in res.output
        with pytest.raises(ValueError, match="no project #999"):
            project_summary(db, 999)

    def test_other_projects_invoices_excluded(
            self, db, sample_client, sample_project):
        other = db.add_project(sample_client["id"], "Other", 10_000,
                               "USD", 50.0, 1.5, 15, "contract")
        _invoice(db, sample_project)
        summary = project_summary(db, other, as_of="2026-11-11")
        assert summary["invoices"] == []
        assert summary["currencies"] == []
        assert summary["unbilled_cents"] == 10_000
