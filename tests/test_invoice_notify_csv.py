"""`invoice notify --csv` (0.57.0): CSV export for the manual reminder.

`invoice notify` is the last command that sends something and records
it — an SMS/WhatsApp reminder on demand, written to the
`message_events` ledger — with no spreadsheet form: an operator who
sent a reminder on demand had no audit artifact of what went out
beyond the terminal scrollback. `--csv PATH` writes the same send as
a spreadsheet: one row with the invoice id, the client, the channel,
the phone, the reminder stage (`Manual`), the outcome (`sent` /
`would send`), and the provider's message sid. It composes with
`--dry-run`, so the preview is archivable exactly like the live send.
"""

import csv
import io
from datetime import date, timedelta

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import NOTIFY_CSV_COLUMNS, notify_csv

HEADER = "invoice_id,client,channel,phone,stage,outcome,provider_sid\n"


def _rows(text):
    return list(csv.reader(io.StringIO(text)))


def _setup(db, sample_project):
    db.set_client_phone(sample_project["client_id"], "+15551234567")
    due = (date.today() - timedelta(days=20)).isoformat()
    iid = db.add_invoice(sample_project["id"], "deposit", 100_000,
                         "USD", status="sent", due_date=due)
    db.update_invoice(iid, stripe_url="https://pay.stripe.test/x")
    return iid


def _twilio_env(monkeypatch):
    for k, v in [("INVOICEGUARD_TWILIO_ACCOUNT_SID", "ACtest123"),
                 ("INVOICEGUARD_TWILIO_AUTH_TOKEN", "test-token"),
                 ("INVOICEGUARD_TWILIO_FROM_NUMBER", "+15550001111")]:
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(
        "invoiceguard.messaging._post_form",
        lambda url, data, sid, token: {"sid": "SMnotify1"})


class TestNotifyCsvLibrary:
    def test_header_and_sent_row(self):
        text = notify_csv(3, "Acme Corp", "whatsapp", "+15551234567",
                          provider_sid="SMabc")
        assert text == HEADER + "3,Acme Corp,whatsapp,'+15551234567,Manual,sent,SMabc\n"
        assert _rows(text)[0] == NOTIFY_CSV_COLUMNS

    def test_dry_run_row(self):
        text = notify_csv(3, "Acme Corp", "sms", "+15551234567",
                          dry_run=True)
        row = _rows(text)[1]
        assert row[5] == "would send"
        assert row[6] == ""  # no provider sid on a preview

    def test_formula_injection_neutralized(self):
        text = notify_csv(1, "=2+5", "sms", "+15551234567",
                          provider_sid="SMx")
        assert _rows(text)[1][1] == "'=2+5"


class TestNotifyCsvCLI:
    def test_dry_run_csv_file(self, db, sample_project, tmp_path):
        iid = _setup(db, sample_project)
        path = tmp_path / "notify.csv"
        res = CliRunner().invoke(
            cli, ["invoice", "notify", str(iid), "--dry-run",
                  "--csv", str(path)])
        assert res.exit_code == 0, res.output
        assert "[dry-run] would send sms to +15551234567" in res.output
        assert f"wrote invoice notify CSV: {path} (1 row)" in res.output
        assert path.read_text() == (
            HEADER + f"{iid},Acme Corp,sms,'+15551234567,Manual,would send,\n")
        assert db.messages(iid) == []  # dry-run records nothing

    def test_dry_run_csv_stdout(self, db, sample_project):
        iid = _setup(db, sample_project)
        res = CliRunner().invoke(
            cli, ["invoice", "notify", str(iid), "--dry-run",
                  "--csv", "-"])
        assert res.exit_code == 0, res.output
        assert res.output == (
            HEADER + f"{iid},Acme Corp,sms,'+15551234567,Manual,would send,\n")
        assert "[dry-run]" not in res.output

    def test_live_csv_file(self, db, sample_project, tmp_path,
                           monkeypatch):
        iid = _setup(db, sample_project)
        _twilio_env(monkeypatch)
        path = tmp_path / "notify.csv"
        res = CliRunner().invoke(
            cli, ["invoice", "notify", str(iid), "--channel", "whatsapp",
                  "--csv", str(path)])
        assert res.exit_code == 0, res.output
        assert "sent whatsapp to +15551234567" in res.output
        assert f"wrote invoice notify CSV: {path} (1 row)" in res.output
        assert path.read_text() == (
            HEADER
            + f"{iid},Acme Corp,whatsapp,'+15551234567,Manual,sent,SMnotify1\n")
        rows = db.messages(iid)
        assert rows and rows[0]["provider_sid"] == "SMnotify1"

    def test_live_csv_stdout(self, db, sample_project, monkeypatch):
        iid = _setup(db, sample_project)
        _twilio_env(monkeypatch)
        res = CliRunner().invoke(
            cli, ["invoice", "notify", str(iid), "--csv", "-"])
        assert res.exit_code == 0, res.output
        assert res.output == (
            HEADER + f"{iid},Acme Corp,sms,'+15551234567,Manual,sent,SMnotify1\n")
        assert "sent sms" not in res.output

    def test_unknown_invoice_errors(self, db, tmp_path):
        path = tmp_path / "notify.csv"
        res = CliRunner().invoke(
            cli, ["invoice", "notify", "99", "--csv", str(path)])
        assert res.exit_code != 0
        assert "no invoice #99" in res.output
        assert not path.exists()
