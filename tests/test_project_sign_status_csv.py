"""CSV export for `project sign-status` (agency-mode slice #44).

The sign-status view was the last read-only view in the app that was
still text-only: every CLI list view, every agency view, and every
dashboard table already exports as a spreadsheet, but the contract
status — deposit-link acknowledgment plus e-signature state — could
only be read off the terminal. `--csv PATH` (or `-` for stdout)
writes the same status as one spreadsheet row through the shared
library call `reports.project_sign_status_csv()`.
"""

import csv
import io
import re

from click.testing import CliRunner

from invoiceguard.cli import cli
from invoiceguard.reports import (
    PROJECT_SIGN_STATUS_CSV_COLUMNS,
    project_sign_status_csv,
)

FAKE_IMAGE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"


def _rows(text):
    return list(csv.DictReader(io.StringIO(text)))


def _bare_project(**overrides):
    project = {
        "id": 1,
        "title": "Website redesign",
        "client_id": 1,
        "contract_ack": 0,
        "contract_ack_at": None,
    }
    project.update(overrides)
    return project


# -- bare library call -----------------------------------------------------

def test_header_matches_text_view_columns():
    out = project_sign_status_csv(_bare_project())
    assert out.splitlines()[0] == ",".join(PROJECT_SIGN_STATUS_CSV_COLUMNS)


def test_no_request_row():
    rows = _rows(project_sign_status_csv(_bare_project(),
                                         client_name="Acme Corp"))
    assert len(rows) == 1
    row = rows[0]
    assert row["project_id"] == "1"
    assert row["project"] == "Website redesign"
    assert row["client"] == "Acme Corp"
    assert row["status"] == "no signature request"
    assert row["signer"] == ""
    assert row["signed_at"] == ""
    assert row["contract_sha256"] == ""
    assert row["acknowledged"] == "no"
    assert row["ack_at"] == ""
    assert row["signing_link"] == ""


def test_acknowledged_row():
    rows = _rows(project_sign_status_csv(
        _bare_project(contract_ack=1,
                      contract_ack_at="2026-12-03T08:00:00"),
        client_name="Acme Corp"))
    assert rows[0]["status"] == "acknowledged"
    assert rows[0]["acknowledged"] == "yes"
    assert rows[0]["ack_at"] == "2026-12-03T08:00:00"
    assert rows[0]["signer"] == ""
    assert rows[0]["signing_link"] == ""


def test_awaiting_signature_row():
    sig = {"status": "pending", "token": "tok_abc",
           "signer_name": None, "signed_at": None,
           "contract_hash": None}
    rows = _rows(project_sign_status_csv(_bare_project(), sig,
                                         client_name="Acme Corp"))
    assert rows[0]["status"] == "awaiting signature"
    assert rows[0]["signing_link"] == "http://127.0.0.1:8000/sign/tok_abc"
    assert rows[0]["signer"] == ""
    assert rows[0]["signed_at"] == ""
    assert rows[0]["contract_sha256"] == ""
    assert rows[0]["acknowledged"] == "no"


def test_awaiting_signature_with_ack_row():
    sig = {"status": "pending", "token": "tok_abc",
           "signer_name": None, "signed_at": None,
           "contract_hash": None}
    rows = _rows(project_sign_status_csv(
        _bare_project(contract_ack=1,
                      contract_ack_at="2026-12-03T08:00:00"),
        sig, client_name="Acme Corp"))
    assert rows[0]["status"] == "awaiting signature"
    assert rows[0]["acknowledged"] == "yes"
    assert rows[0]["ack_at"] == "2026-12-03T08:00:00"


def test_signed_row():
    sig = {"status": "signed", "token": "tok_abc",
           "signer_name": "Jane Client",
           "signed_at": "2026-12-03T09:00:00",
           "contract_hash": "a" * 64}
    rows = _rows(project_sign_status_csv(
        _bare_project(contract_ack=1,
                      contract_ack_at="2026-12-03T09:00:00"),
        sig, client_name="Acme Corp"))
    assert rows[0]["status"] == "signed"
    assert rows[0]["signer"] == "Jane Client"
    assert rows[0]["signed_at"] == "2026-12-03T09:00:00"
    assert rows[0]["contract_sha256"] == "a" * 64
    assert rows[0]["acknowledged"] == "yes"
    assert rows[0]["signing_link"] == ""


def test_formula_injection_neutralized():
    rows = _rows(project_sign_status_csv(
        _bare_project(title="=2+2"),
        client_name="@evil"))
    assert rows[0]["project"] == "'=2+2"
    assert rows[0]["client"] == "'@evil"


# -- CLI -------------------------------------------------------------------

def _seed(home):
    r = CliRunner()
    r.invoke(cli, ["client", "add", "--name", "Hooli"])
    r.invoke(cli, ["project", "create", "--client", "Hooli",
                   "--title", "Intranet", "--amount", "1000"])
    return r


def test_cli_csv_stdout_no_request(home):
    r = _seed(home)
    res = r.invoke(cli, ["project", "sign-status", "1", "--csv", "-"])
    assert res.exit_code == 0, res.output
    # The CSV replaces the text view — no text-view phrasing leaks in.
    assert "project #1: no signature request yet" not in res.output
    rows = _rows(res.output)
    assert rows[0]["status"] == "no signature request"
    assert rows[0]["project"] == "Intranet"
    assert rows[0]["client"] == "Hooli"
    assert rows[0]["acknowledged"] == "no"


def test_cli_csv_stdout_pending(home, db, sample_project):
    token = db.create_signature_request(sample_project["id"])
    r = CliRunner()
    res = r.invoke(cli, ["project", "sign-status", "1", "--csv", "-"])
    assert res.exit_code == 0, res.output
    rows = _rows(res.output)
    assert rows[0]["status"] == "awaiting signature"
    assert rows[0]["signing_link"] == f"http://127.0.0.1:8000/sign/{token}"
    assert rows[0]["client"] == "Acme Corp"
    assert rows[0]["acknowledged"] == "no"


def test_cli_csv_stdout_signed(home, db, sample_project):
    token = db.create_signature_request(sample_project["id"])
    db.sign_contract(token, "Jane Client", FAKE_IMAGE)
    r = CliRunner()
    res = r.invoke(cli, ["project", "sign-status", "1", "--csv", "-"])
    assert res.exit_code == 0, res.output
    rows = _rows(res.output)
    assert rows[0]["status"] == "signed"
    assert rows[0]["signer"] == "Jane Client"
    assert re.fullmatch(r"[0-9a-f]{64}", rows[0]["contract_sha256"])
    assert rows[0]["signed_at"] != ""
    assert rows[0]["acknowledged"] == "yes"
    assert rows[0]["ack_at"] != ""
    assert rows[0]["signing_link"] == ""


def test_cli_csv_stdout_acknowledged_only(home):
    r = CliRunner()
    r.invoke(cli, ["client", "add", "--name", "Hooli"])
    r.invoke(cli, ["project", "create", "--client", "Hooli",
                   "--title", "T", "--amount", "500", "--ack"])
    res = r.invoke(cli, ["project", "sign-status", "1", "--csv", "-"])
    assert res.exit_code == 0, res.output
    rows = _rows(res.output)
    assert rows[0]["status"] == "acknowledged"
    assert rows[0]["acknowledged"] == "yes"
    assert rows[0]["ack_at"] != ""


def test_cli_csv_file_writes_and_prints_text(home, tmp_path):
    r = _seed(home)
    r.invoke(cli, ["project", "sign-request", "1"])
    path = tmp_path / "sign-status.csv"
    res = r.invoke(cli, ["project", "sign-status", "1",
                         "--csv", str(path)])
    assert res.exit_code == 0, res.output
    assert "awaiting signature" in res.output
    assert f"wrote project sign-status CSV: {path} (1 row)" in res.output
    rows = _rows(path.read_text(encoding="utf-8"))
    assert rows[0]["status"] == "awaiting signature"


def test_cli_csv_unknown_project(home):
    r = CliRunner()
    res = r.invoke(cli, ["project", "sign-status", "999", "--csv", "-"])
    assert res.exit_code != 0
    assert "no project #999" in res.output
