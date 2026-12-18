"""`payment list` (0.65.0): the money-in ledger from the CLI.

`payout list` showed every payout newest first, and `payment
show` (v0.64.0) showed one payment in full, but the payment
ledger as a whole was still only reachable per invoice
(`invoice show`) or as the `invoice report --payments-csv`
export: "what money came in, from whom, and does the attributed
freelancer need paying now" meant opening invoices one by one.
`payment list` is the money-in mirror of `payout list`: newest
first, filterable by invoice / client / freelancer, with the
same per-currency payout timing `payment show` appends,
per-currency totals, and a `--csv` export of exactly the listed
rows. Read-only.
"""

import csv
import io

import pytest
from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import payment_list, payment_list_csv


def _pay(db, iid, cents, paid_at, **kw):
    db.record_payment(iid, cents, paid_at=paid_at, **kw)
    return max(db.payments(iid), key=lambda p: p["id"])["id"]


def _seed(db, sample_project):
    """Ali (monthly, day 1) on an Acme USD invoice with two
    payments, plus an unassigned EUR payment from another client.
    Returns (fid, usd_iid, eur_iid, [pay ids oldest first])."""
    fid = db.add_freelancer("Ali R.", "ali@example.test",
                            split_pct=70.0,
                            payout_cadence="monthly",
                            payout_day=1)
    iid = db.add_invoice(sample_project["id"], "milestone",
                         100_000, "USD", status="sent",
                         due_date="2026-11-01")
    db.assign_invoice_freelancer(iid, fid)
    p1 = _pay(db, iid, 20_000, "2026-10-25T10:00:00", method="bank")
    p2 = _pay(db, iid, 30_000, "2026-11-20T10:00:00",
              method="card", note="second instalment")
    cid = db.add_client("Euro Co", "pay@euro.test")
    pid = db.add_project(cid, "Brand", 50_000, "EUR",
                         50.0, 1.5, 15, "contract")
    eur = db.add_invoice(pid, "final", 50_000, "EUR",
                         status="sent", due_date="2026-12-10")
    p3 = _pay(db, eur, 50_000, "2026-12-05T09:00:00", method="bank")
    return fid, iid, eur, [p1, p2, p3]


class TestPaymentList:
    def test_newest_first_timing_unassigned_and_totals(
            self, db, sample_project):
        fid, iid, eur, (p1, p2, p3) = _seed(db, sample_project)
        res = CliRunner().invoke(
            cli, ["payment", "list", "--as-of", "2026-12-16"])
        assert res.exit_code == 0, res.output
        lines = res.output.strip().splitlines()
        # Newest first: the December EUR payment leads.
        assert lines[0].startswith(f"#{p3:>3}  Euro Co")
        assert "EUR" in lines[0] and "500.00" in lines[0]
        assert "2026-12-05" in lines[0]
        assert f"invoice #{eur} (final, paid)" in lines[0]
        assert "freelancer unassigned" in lines[0]
        assert "payout" not in lines[0].split("unassigned")[1]
        # No payout recorded since the Dec 1 run: overdue, on
        # both of Ali's rows (per-currency timing, like show).
        for line, pid in ((lines[1], p2), (lines[2], p1)):
            assert line.startswith(f"#{pid:>3}  Acme Corp")
            assert f"invoice #{iid} (milestone, partially-paid)" \
                in line
            assert "freelancer Ali R.  payout overdue " \
                "(missed 2026-12-01)" in line
        assert '"second instalment"' in lines[1]
        # Currencies never mixed in the totals.
        assert lines[3:] == ["total: EUR 500.00 (1 payment)",
                             "total: USD 500.00 (2 payments)"]

    def test_filters_combine(self, db, sample_project):
        fid, iid, eur, (p1, p2, p3) = _seed(db, sample_project)
        acme = sample_project["client_id"]
        rows = payment_list(db, client_id=acme,
                            as_of="2026-12-16")
        assert [r["id"] for r in rows] == [p2, p1]
        assert all(r["payout_status"] == "overdue" for r in rows)
        assert rows[0]["missed_payout_date"] == "2026-12-01"
        rows = payment_list(db, freelancer_id=fid,
                            as_of="2026-12-16")
        assert [r["id"] for r in rows] == [p2, p1]
        rows = payment_list(db, invoice_id=eur,
                            as_of="2026-12-16")
        assert [r["id"] for r in rows] == [p3]
        assert rows[0]["freelancer_name"] is None
        assert rows[0]["payout_status"] is None
        # Combined filters intersect: Acme + the EUR invoice is
        # empty, not an error.
        assert payment_list(db, client_id=acme, invoice_id=eur,
                            as_of="2026-12-16") == []
        res = CliRunner().invoke(
            cli, ["payment", "list", "--freelancer", str(fid),
                  "--as-of", "2026-12-16"])
        assert res.exit_code == 0, res.output
        assert "Euro Co" not in res.output
        assert res.output.strip().splitlines()[-1] == \
            "total: USD 500.00 (2 payments)"

    def test_unknown_ids_and_bad_as_of_are_clean_errors(
            self, db, sample_project):
        _seed(db, sample_project)
        for flag, word in (("--invoice", "invoice"),
                           ("--client", "client"),
                           ("--freelancer", "freelancer")):
            res = CliRunner().invoke(
                cli, ["payment", "list", flag, "999"])
            assert res.exit_code != 0
            assert f"no {word} #999" in res.output
            with pytest.raises(ValueError,
                               match=f"no {word} #999"):
                payment_list(db, **{f"{word}_id": 999})
        res = CliRunner().invoke(
            cli, ["payment", "list", "--as-of", "not-a-date"])
        assert res.exit_code != 0
        assert "bad --as-of date" in res.output

    def test_empty_ledger_and_header_only_csv(self, db):
        res = CliRunner().invoke(cli, ["payment", "list"])
        assert res.exit_code == 0, res.output
        assert res.output.strip() == "no payments recorded"
        res = CliRunner().invoke(
            cli, ["payment", "list", "--csv", "-"])
        assert res.exit_code == 0, res.output
        rows = list(csv.reader(io.StringIO(res.output)))
        assert len(rows) == 1
        assert rows[0][:3] == ["payment_id", "invoice_id",
                               "invoice_kind"]
        assert payment_list_csv([]) == res.output

    def test_csv_exports_exactly_the_filtered_rows(
            self, db, sample_project, tmp_path):
        fid, iid, eur, (p1, p2, p3) = _seed(db, sample_project)
        p4 = _pay(db, iid, 1_000, "2026-12-06T10:00:00",
             method="bank", note="=2+2")
        out = tmp_path / "payments.csv"
        res = CliRunner().invoke(
            cli, ["payment", "list", "--invoice", str(iid),
                  "--as-of", "2026-12-16",
                  "--csv", str(out)])
        assert res.exit_code == 0, res.output
        assert f"wrote payment list CSV: {out} (3 rows)" \
            in res.output
        rows = list(csv.DictReader(
            io.StringIO(out.read_text(encoding="utf-8"))))
        assert [int(r["payment_id"]) for r in rows] == \
            [p4, p2, p1]  # newest first, EUR row excluded
        assert rows[1]["client"] == "Acme Corp"
        assert rows[1]["project"] == "Website redesign"
        assert rows[1]["freelancer"] == "Ali R."
        assert rows[1]["amount"] == "300.00"
        assert rows[1]["currency"] == "USD"
        assert rows[1]["invoice_status"] == "partially-paid"
        assert rows[1]["payout_status"] == "overdue"
        assert rows[1]["payout_date"] == "2026-12-01"
        # Formula-injection note is neutralized, not executed.
        assert rows[0]["note"] == "'=2+2"
        # '-' prints the same CSV instead of the text list.
        res = CliRunner().invoke(
            cli, ["payment", "list", "--invoice", str(eur),
                  "--as-of", "2026-12-16", "--csv", "-"])
        assert res.exit_code == 0, res.output
        rows = list(csv.DictReader(io.StringIO(res.output)))
        assert len(rows) == 1
        assert rows[0]["freelancer"] == ""
        assert rows[0]["payout_status"] == ""
        assert rows[0]["payout_date"] == ""

    def test_voided_after_payment_still_lists(
            self, db, sample_project):
        iid = db.add_invoice(sample_project["id"], "milestone",
                             40_000, "USD", status="sent",
                             due_date="2026-11-01")
        pay = _pay(db, iid, 10_000, "2026-10-20T10:00:00",
                   method="bank")
        db.update_invoice(iid, status="void")
        rows = payment_list(db, as_of="2026-12-16")
        assert [r["id"] for r in rows] == [pay]
        assert rows[0]["invoice_status"] == "void"
        res = CliRunner().invoke(
            cli, ["payment", "list", "--as-of", "2026-12-16"])
        assert res.exit_code == 0, res.output
        assert f"invoice #{iid} (milestone, void)" in res.output
        assert "total: USD 100.00 (1 payment)" in res.output
