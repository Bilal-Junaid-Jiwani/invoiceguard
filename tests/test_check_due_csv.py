"""`check-due --csv` (0.55.0): CSV export for the dunning run.

`check-due` is the one command that prints facts — what was sent, what
was skipped, what failed — with no spreadsheet form, so an operator
wiring up cron had no audit artifact of the run beyond the terminal
scrollback. `--csv PATH` writes the same run as a spreadsheet: one row
per result in the same order the text lines print them, with the
invoice id, the stage, the outcome (sent / would send / skipped /
failed), the recipient and subject, the SMS/WhatsApp channel and phone
when the day-15 escalation also went out, and the reason — the skip
reason, the send failure, or a message-send failure — in the note
column. It composes with `--dry-run`, so the preview is archivable
exactly like the live run.
"""

import csv
import io
from datetime import date, timedelta

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.db import DB
from invoiceguard.dunning import check_due
from invoiceguard.reports import CHECK_DUE_CSV_COLUMNS, check_due_csv

TWILIO_CFG = {
    "account_sid": "ACtest123",
    "auth_token": "test-token",
    "from_number": "+15550001111",
}

SMTP_YAML = (
    "smtp:\n  host: smtp.acme.test\n  port: 587\n  username: u\n"
    "  password: p\n  from_addr: me@acme.test\n  use_tls: false\n"
)

HEADER = ("invoice_id,stage,outcome,to,subject,message_channel,"
          "message_to,note\n")


def _overdue_invoice(db, sample_project, days=2):
    due = (date.today() - timedelta(days=days)).isoformat()
    iid = db.add_invoice(sample_project["id"], "deposit", 100_000,
                         "USD", status="sent", due_date=due)
    db.update_invoice(iid, stripe_url="https://pay.stripe.test/x")
    return iid


def _rows(text):
    return list(csv.reader(io.StringIO(text)))


class TestCheckDueCsvLibrary:
    def test_sent_row(self, db, sample_project, smtp_cfg, monkeypatch):
        sent = []
        monkeypatch.setattr(
            "invoiceguard.dunning.send_email",
            lambda cfg, to, subject, body: sent.append(to))
        _overdue_invoice(db, sample_project, days=2)

        rows = _rows(check_due_csv(check_due(db, smtp_cfg)))

        assert rows[0] == CHECK_DUE_CSV_COLUMNS
        assert rows[1][0] == "1"
        assert rows[1][1] == "day1"
        assert rows[1][2] == "sent"
        assert rows[1][3] == "billing@acme.test"
        assert "Website redesign" in rows[1][4]
        assert rows[1][5] == "" and rows[1][6] == "" and rows[1][7] == ""
        assert sent == ["billing@acme.test"]

    def test_dry_run_row_is_would_send(self, db, sample_project, smtp_cfg,
                                       monkeypatch):
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            lambda *a: (_ for _ in ()).throw(
                                AssertionError("dry run must not send")))
        _overdue_invoice(db, sample_project, days=2)

        rows = _rows(check_due_csv(
            check_due(db, smtp_cfg, dry_run=True), dry_run=True))

        assert rows[1][1] == "day1"
        assert rows[1][2] == "would send"
        assert rows[1][7] == ""

    def test_skipped_no_email_row(self, db, smtp_cfg, monkeypatch):
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            lambda *a: (_ for _ in ()).throw(
                                AssertionError("must not send")))
        cid = db.add_client("No Email", None)
        pid = db.add_project(cid, "Work", 100_000, contract_md="x")
        due = (date.today() - timedelta(days=2)).isoformat()
        db.add_invoice(pid, "final", 100_000, "USD", status="sent",
                       due_date=due)

        rows = _rows(check_due_csv(check_due(db, smtp_cfg)))

        assert rows[1][1] == "day1"
        assert rows[1][2] == "skipped"
        assert rows[1][3] == ""  # no recipient on file
        assert "no email" in rows[1][7]

    def test_disabled_policy_row_has_empty_stage(self, db, sample_project,
                                                 smtp_cfg, monkeypatch):
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            lambda *a: (_ for _ in ()).throw(
                                AssertionError("must not send")))
        db.set_client_dunning_policy(sample_project["client_id"],
                                     day1=0, day7=0, day15=0)
        _overdue_invoice(db, sample_project, days=30)

        rows = _rows(check_due_csv(check_due(db, smtp_cfg)))

        assert rows[1][1] == ""  # no stage was picked
        assert rows[1][2] == "skipped"
        assert "dunning disabled" in rows[1][7]

    def test_failed_send_row(self, db, sample_project, smtp_cfg,
                             monkeypatch):
        def _boom(*a, **k):
            raise OSError("421 transient failure from relay")

        monkeypatch.setattr("invoiceguard.dunning.send_email", _boom)
        _overdue_invoice(db, sample_project, days=2)

        rows = _rows(check_due_csv(check_due(db, smtp_cfg)))

        assert rows[1][2] == "failed"
        assert "email send failed" in rows[1][7]
        assert "421 transient failure" in rows[1][7]

    def test_day15_message_columns(self, db, sample_project, smtp_cfg,
                                   monkeypatch):
        db.set_client_phone(sample_project["client_id"], "+15551234567")
        iid = _overdue_invoice(db, sample_project, days=20)
        db.record_dunning(iid, "day1")
        db.record_dunning(iid, "day7")
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            lambda *a: None)
        monkeypatch.setattr("invoiceguard.dunning.send_message",
                            lambda *a, **k: {"sid": "SM1"})

        rows = _rows(check_due_csv(
            check_due(db, smtp_cfg, messaging_cfg=TWILIO_CFG)))

        assert rows[1][1] == "day15"
        assert rows[1][2] == "sent"
        assert rows[1][5] == "sms"
        # A leading "+" is a CSV formula lead character, so the phone
        # is neutralized like in the client/freelancer list exports.
        assert rows[1][6] == "'+15551234567"
        assert rows[1][7] == ""

    def test_message_failure_lands_in_note_not_outcome(
            self, db, sample_project, smtp_cfg, monkeypatch):
        db.set_client_phone(sample_project["client_id"], "+15551234567")
        iid = _overdue_invoice(db, sample_project, days=20)
        db.record_dunning(iid, "day1")
        db.record_dunning(iid, "day7")
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            lambda *a: None)

        def _msg_boom(*a, **k):
            raise RuntimeError("Twilio 21211: invalid number")

        monkeypatch.setattr("invoiceguard.dunning.send_message", _msg_boom)

        rows = _rows(check_due_csv(
            check_due(db, smtp_cfg, messaging_cfg=TWILIO_CFG)))

        # The email went out, so the outcome is still "sent" — the
        # failed message is a note, exactly like the text run's
        # "  ! message failed:" line.
        assert rows[1][2] == "sent"
        assert rows[1][5] == "" and rows[1][6] == ""
        assert "Twilio 21211" in rows[1][7]

    def test_bare_library_call_and_formula_injection(self):
        text = check_due_csv([
            {"invoice_id": 3, "stage": "day7",
             "to": "billing@acme.test",
             "subject": "=2+5+cmd|' /C calc'!A0",
             "skipped": "@evil reason"},
            {"invoice_id": 4, "stage": "day1", "to": "a@b.test",
             "subject": "Quick nudge", "dry_run": True},
        ])
        rows = _rows(text)
        assert rows[0] == CHECK_DUE_CSV_COLUMNS
        # A bare call treats a non-skipped, non-failed row as sent.
        assert rows[1][2] == "skipped"
        assert rows[1][4] == "'=2+5+cmd|' /C calc'!A0"
        assert rows[1][7] == "'@evil reason"
        assert rows[2][2] == "sent"

    def test_empty_run_is_header_only(self):
        assert check_due_csv([]) == HEADER


class TestCheckDueCsvCLI:
    def _seed(self, home):
        r = CliRunner()
        r.invoke(cli, ["client", "add", "--name", "Hooli",
                       "--email", "billing@hooli.test"])
        r.invoke(cli, ["project", "create", "--client", "Hooli",
                       "--title", "Intranet", "--amount", "1000"])
        db = DB(home / "invoiceguard.db")
        due = (date.today() - timedelta(days=2)).isoformat()
        db.add_invoice(1, "deposit", 50_000, "USD", status="sent",
                       due_date=due)
        db.close()
        return r

    def test_cli_file_mode_writes_csv_and_still_prints_text(
            self, home, monkeypatch, tmp_path):
        (home / "config.yaml").write_text(SMTP_YAML)
        r = self._seed(home)
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            lambda *a: None)
        out = tmp_path / "run.csv"

        res = r.invoke(cli, ["check-due", "--csv", str(out)])
        assert res.exit_code == 0, res.output
        assert "sent day1 to billing@hooli.test (invoice #1)" in res.output
        assert f"wrote check-due CSV: {out} (1 rows)" in res.output
        rows = _rows(out.read_text())
        assert rows[0] == CHECK_DUE_CSV_COLUMNS
        assert rows[1][1] == "day1" and rows[1][2] == "sent"

    def test_cli_stdout_mode_prints_only_csv(self, home, monkeypatch):
        (home / "config.yaml").write_text(SMTP_YAML)
        r = self._seed(home)
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            lambda *a: None)

        res = r.invoke(cli, ["check-due", "--csv", "-"])
        assert res.exit_code == 0, res.output
        assert res.output.startswith(HEADER)
        assert "sent day1" not in res.output
        assert "wrote check-due CSV" not in res.output

    def test_cli_dry_run_and_csv_compose(self, home, monkeypatch, tmp_path):
        (home / "config.yaml").write_text(SMTP_YAML)
        r = self._seed(home)
        monkeypatch.setattr(
            "invoiceguard.dunning.send_email",
            lambda *a: (_ for _ in ()).throw(
                AssertionError("dry run must not send")))
        out = tmp_path / "preview.csv"

        res = r.invoke(cli, ["check-due", "--dry-run", "--csv",
                             str(out)])
        assert res.exit_code == 0, res.output
        assert "would send day1" in res.output
        assert f"wrote check-due CSV: {out} (1 rows)" in res.output
        rows = _rows(out.read_text())
        assert rows[1][2] == "would send"
        db = DB(home / "invoiceguard.db")
        assert db.sent_stages(1) == set()
        db.close()

    def test_cli_dry_run_stdout_csv_needs_no_smtp(self, home, monkeypatch):
        # No config.yaml at all: the live run refuses, the dry-run
        # preview (with its CSV) runs.
        r = self._seed(home)
        monkeypatch.setattr(
            "invoiceguard.dunning.send_email",
            lambda *a: (_ for _ in ()).throw(
                AssertionError("dry run must not send")))
        assert r.invoke(cli, ["check-due", "--csv", "-"]).exit_code != 0

        res = r.invoke(cli, ["check-due", "--dry-run", "--csv", "-"])
        assert res.exit_code == 0, res.output
        assert res.output.startswith(HEADER)
        assert ",day1,would send," in res.output

    def test_cli_empty_run_header_only_csv(self, home, tmp_path):
        (home / "config.yaml").write_text(SMTP_YAML)
        out = tmp_path / "empty.csv"
        res = CliRunner().invoke(cli, ["check-due", "--csv", str(out)])
        assert res.exit_code == 0, res.output
        assert "nothing due — no emails sent" in res.output
        assert f"wrote check-due CSV: {out} (0 rows)" in res.output
        assert out.read_text() == HEADER

        res2 = CliRunner().invoke(cli, ["check-due", "--csv", "-"])
        assert res2.exit_code == 0, res2.output
        assert res2.output == HEADER
        assert "nothing due" not in res2.output
