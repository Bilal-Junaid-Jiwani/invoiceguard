"""`check-due --dry-run` (0.52.0): preview the dunning run without
sending anything or recording anything.

`check-due` sends real emails (and the day-15 SMS/WhatsApp) and records
each stage, so until now there was no way to see what a run would do —
an operator wiring up cron, or editing a template, had to either send
real dunning or trust the config. A dry run picks the same stages,
renders the same templates (so a broken template still fails loudly),
and reports the same skips — but sends nothing, records nothing, and
flips no invoice to overdue, so the stages go out on the next real
run exactly as if the preview had never happened. It needs no SMTP
configuration, so it also previews the first run before SMTP is set up.
"""

from datetime import date, timedelta

import pytest
from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.db import DB
from invoiceguard.dunning import check_due

TWILIO_CFG = {
    "account_sid": "ACtest123",
    "auth_token": "test-token",
    "from_number": "+15550001111",
}

SMTP_YAML = (
    "smtp:\n  host: smtp.acme.test\n  port: 587\n  username: u\n"
    "  password: p\n  from_addr: me@acme.test\n  use_tls: false\n"
)


def _overdue_invoice(db, sample_project, days=20):
    due = (date.today() - timedelta(days=days)).isoformat()
    iid = db.add_invoice(sample_project["id"], "deposit", 100_000,
                         "USD", status="sent", due_date=due)
    db.update_invoice(iid, stripe_url="https://pay.stripe.test/x")
    return iid


def _must_not_send(*a, **k):
    raise AssertionError("dry run must not send")


class TestDryRunSendsNothing:
    def test_dry_run_sends_nothing_and_records_nothing(
            self, db, sample_project, smtp_cfg, home, monkeypatch):
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            _must_not_send)
        iid = _overdue_invoice(db, sample_project, days=2)

        results = check_due(db, smtp_cfg, dry_run=True)

        assert [r["stage"] for r in results] == ["day1"]
        assert results[0]["dry_run"] is True
        assert results[0]["to"] == "billing@acme.test"
        assert "Website redesign" in results[0]["subject"]
        # Nothing recorded, nothing flipped: the run left no trace.
        assert db.sent_stages(iid) == set()
        assert db.get_invoice(iid)["status"] == "sent"

    def test_dry_run_repeats_the_same_stage(self, db, sample_project,
                                            smtp_cfg, home, monkeypatch):
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            _must_not_send)
        _overdue_invoice(db, sample_project, days=2)
        assert [r["stage"] for r in check_due(db, smtp_cfg,
                                              dry_run=True)] == ["day1"]
        assert [r["stage"] for r in check_due(db, smtp_cfg,
                                              dry_run=True)] == ["day1"]

    def test_live_run_after_dry_run_still_sends_the_stage(
            self, db, sample_project, smtp_cfg, home, monkeypatch):
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            _must_not_send)
        iid = _overdue_invoice(db, sample_project, days=2)
        assert check_due(db, smtp_cfg, dry_run=True)[0]["stage"] == "day1"

        sent = []
        monkeypatch.setattr(
            "invoiceguard.dunning.send_email",
            lambda cfg, to, subject, body: sent.append(to))
        results = check_due(db, smtp_cfg)
        assert [r["stage"] for r in results] == ["day1"]
        assert "dry_run" not in results[0]
        assert sent == ["billing@acme.test"]
        assert db.sent_stages(iid) == {"day1"}
        assert db.get_invoice(iid)["status"] == "overdue"


class TestDryRunDay15Message:
    def _day15_invoice(self, db, sample_project):
        db.set_client_phone(sample_project["client_id"], "+15551234567")
        iid = _overdue_invoice(db, sample_project, days=20)
        db.record_dunning(iid, "day1")
        db.record_dunning(iid, "day7")
        return iid

    def test_day15_message_is_previewed_not_sent(
            self, db, sample_project, smtp_cfg, monkeypatch):
        iid = self._day15_invoice(db, sample_project)
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            lambda *a: None)
        monkeypatch.setattr("invoiceguard.dunning.send_message",
                            _must_not_send)

        results = check_due(db, smtp_cfg, messaging_cfg=TWILIO_CFG,
                            dry_run=True)

        assert results[0]["stage"] == "day15"
        assert results[0]["dry_run"] is True
        assert results[0]["message_channel"] == "sms"
        assert results[0]["message_to"] == "+15551234567"
        assert db.sent_stages(iid) == {"day1", "day7"}
        assert db.messages(iid) == []

    def test_message_already_sent_is_not_previewed_again(
            self, db, sample_project, smtp_cfg, monkeypatch):
        iid = self._day15_invoice(db, sample_project)
        db.record_message(iid, "sms", "day15", "+15551234567",
                          provider_sid="SM1")
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            lambda *a: None)
        monkeypatch.setattr("invoiceguard.dunning.send_message",
                            _must_not_send)

        results = check_due(db, smtp_cfg, messaging_cfg=TWILIO_CFG,
                            dry_run=True)

        assert results[0]["stage"] == "day15"
        assert "message_to" not in results[0]
        assert len(db.messages(iid)) == 1


class TestDryRunSkips:
    def _client_project_invoice(self, db, name, email, days):
        cid = db.add_client(name, email)
        pid = db.add_project(cid, "Work", 100_000, contract_md="x")
        due = (date.today() - timedelta(days=days)).isoformat()
        iid = db.add_invoice(pid, "final", 100_000, "USD", status="sent",
                             due_date=due)
        db.update_invoice(iid, stripe_url="https://pay.stripe.test/x")
        return iid

    def test_no_email_client_skipped_in_dry_run(
            self, db, smtp_cfg, home, monkeypatch):
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            _must_not_send)
        iid = self._client_project_invoice(db, "No Email", None, days=2)

        results = check_due(db, smtp_cfg, dry_run=True)

        assert results[0]["stage"] == "day1"
        assert "no email" in results[0]["skipped"]
        assert db.sent_stages(iid) == set()

    def test_disabled_policy_client_skipped_in_dry_run(
            self, db, sample_project, smtp_cfg, home, monkeypatch):
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            _must_not_send)
        db.set_client_dunning_policy(sample_project["client_id"],
                                     day1=0, day7=0, day15=0)
        _overdue_invoice(db, sample_project, days=30)

        results = check_due(db, smtp_cfg, dry_run=True)

        assert results[0]["stage"] is None
        assert "dunning disabled" in results[0]["skipped"]


class TestDryRunRendersTemplates:
    def test_missing_template_still_fails(self, db, sample_project,
                                          smtp_cfg, home, monkeypatch):
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            _must_not_send)
        _overdue_invoice(db, sample_project, days=2)
        (home / "templates" / "day1.md").unlink()

        with pytest.raises(FileNotFoundError,
                           match="dunning template missing"):
            check_due(db, smtp_cfg, dry_run=True)


class TestCheckDueDryRunCLI:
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

    def test_cli_dry_run_prints_would_send_and_writes_nothing(
            self, home, monkeypatch):
        (home / "config.yaml").write_text(SMTP_YAML)
        r = self._seed(home)
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            _must_not_send)

        res = r.invoke(cli, ["check-due", "--dry-run"])
        assert res.exit_code == 0, res.output
        assert "would send day1 to billing@hooli.test (invoice #1)" \
            in res.output
        assert "dry run: 1 stage(s) would be sent — nothing sent, " \
            "nothing recorded" in res.output
        assert "sent day1" not in res.output

        # The preview is repeatable and leaves no trace: a second
        # dry run previews the same stage, and the live run after it
        # still sends day1.
        res2 = r.invoke(cli, ["check-due", "--dry-run"])
        assert "would send day1" in res2.output
        db = DB(home / "invoiceguard.db")
        assert db.sent_stages(1) == set()
        assert db.get_invoice(1)["status"] == "sent"
        db.close()

    def test_cli_dry_run_needs_no_smtp(self, home, monkeypatch):
        # No config.yaml at all: the live run refuses, the preview runs.
        r = self._seed(home)
        monkeypatch.setattr("invoiceguard.dunning.send_email",
                            _must_not_send)
        assert r.invoke(cli, ["check-due"]).exit_code != 0

        res = r.invoke(cli, ["check-due", "--dry-run"])
        assert res.exit_code == 0, res.output
        assert "would send day1" in res.output

    def test_cli_dry_run_nothing_due(self, home):
        (home / "config.yaml").write_text(SMTP_YAML)
        res = CliRunner().invoke(cli, ["check-due", "--dry-run"])
        assert res.exit_code == 0, res.output
        assert "nothing due — nothing would be sent" in res.output
