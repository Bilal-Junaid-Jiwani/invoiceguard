"""Agency-mode slice #45: SMS / WhatsApp reminders on the invoice
detail timeline.

`invoice notify` and the day-15 SMS escalation record every reminder
in `message_events` — and `DB.messages()` could read them back — but
no view anywhere showed them: the detail page's timeline, "the one
chronological record of the invoice's life", dropped them, and the
timeline CSV with it. This slice puts the reminders on the timeline
(page + CSV): one row per recorded message, in the same chronological
order the page prints everything else, with the channel (`sms` /
`whatsapp`) in the CSV method column and the reminder stage (`Day 1`
/ `Day 7` / `Day 15` / `Manual`) in the stage column. The page label
is `<Channel> reminder — <Stage>` (`SMS reminder — Day 15`,
`WhatsApp reminder — Manual`). Read-only.
"""

from __future__ import annotations

import csv
import io
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from invoiceguard.reports import (
    INVOICE_TIMELINE_CSV_COLUMNS,
    invoice_timeline_csv,
)
from invoiceguard.web import db as wdb
from invoiceguard.web.main import app


def _invoice(db, project, cents, status, currency="USD",
             due_date="2026-12-01"):
    return db.add_invoice(project["id"], "final", cents, currency,
                          status=status, due_date=due_date)


def _set_dates(db, iid, sent_at=None):
    conn = sqlite3.connect(os.environ["INVOICEGUARD_DB"])
    if sent_at is not None:
        conn.execute("UPDATE invoices SET sent_at = ? WHERE id = ?",
                     (sent_at, iid))
    conn.commit()
    conn.close()


def _message_event(db, iid, channel, stage, sent_at,
                   to_addr="+10000000000"):
    conn = sqlite3.connect(os.environ["INVOICEGUARD_DB"])
    conn.execute(
        "INSERT INTO message_events(invoice_id, channel, stage, "
        "to_addr, sent_at) VALUES (?,?,?,?,?)",
        (iid, channel, stage, to_addr, sent_at))
    conn.commit()
    conn.close()


def _dunning_event(db, iid, stage, sent_at):
    conn = sqlite3.connect(os.environ["INVOICEGUARD_DB"])
    conn.execute(
        "INSERT INTO dunning_events(invoice_id, stage, sent_at) "
        "VALUES (?,?,?)", (iid, stage, sent_at))
    conn.commit()
    conn.close()


@pytest.fixture()
def tc(db):
    """TestClient for the dashboard, seeded through the core DB."""
    wdb.init_db()  # web tables (dunning_events, message_events, ...) on the same DB
    with TestClient(app) as client:
        yield client


def _csv_rows(res):
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/csv")
    return list(csv.reader(io.StringIO(res.text)))


def _timeline_invoice(db, sample_project):
    """Invoice with reminders interleaved with the other timeline
    kinds: sent → manual WhatsApp → day1 → day15 SMS → payment."""
    iid = _invoice(db, sample_project, 50_000, "overdue",
                   due_date="2026-10-07")
    _set_dates(db, iid, sent_at="2026-10-01T09:00:00+00:00")
    _message_event(db, iid, "whatsapp", "manual",
                   "2026-10-03T09:00:00+00:00")
    _dunning_event(db, iid, "day1", "2026-10-08T09:00:00+00:00")
    _message_event(db, iid, "sms", "day15",
                   "2026-10-16T09:00:00+00:00")
    db.record_payment(iid, 20_000, method="bank",
                      paid_at="2026-10-20T09:00:00+00:00")
    return iid


def test_csv_message_rows_in_page_order(tc, db, sample_project):
    iid = _timeline_invoice(db, sample_project)
    rows = _csv_rows(tc.get(f"/invoices/{iid}/timeline.csv"))
    assert rows[0] == INVOICE_TIMELINE_CSV_COLUMNS
    assert rows[1:] == [
        [str(iid), "2026-10-01", "Invoice sent", "", "", "", ""],
        [str(iid), "2026-10-03", "Reminder", "", "", "whatsapp",
         "Manual"],
        [str(iid), "2026-10-08", "Escalation", "", "", "", "Day 1"],
        [str(iid), "2026-10-16", "Reminder", "", "", "sms", "Day 15"],
        [str(iid), "2026-10-20", "Payment received", "200.00", "USD",
         "bank", ""],
    ]


def test_messages_on_detail_page(tc, db, sample_project):
    iid = _timeline_invoice(db, sample_project)
    res = tc.get(f"/invoices/{iid}")
    assert res.status_code == 200, res.text
    body = res.text
    assert "WhatsApp reminder — Manual" in body
    assert "SMS reminder — Day 15" in body
    # Same chronological order as the CSV: manual reminder before the
    # day-1 escalation, SMS reminder after it.
    assert (body.index("WhatsApp reminder — Manual")
            < body.index("Escalation — Day 1 notice")
            < body.index("SMS reminder — Day 15"))


def test_csv_formula_injection_neutralized_channel(tc, db,
                                                   sample_project):
    iid = _invoice(db, sample_project, 50_000, "sent")
    # A hostile channel value stored in the ledger must not become a
    # live formula in the spreadsheet.
    _message_event(db, iid, "=2+5", "manual",
                   "2026-10-03T09:00:00+00:00")
    rows = _csv_rows(tc.get(f"/invoices/{iid}/timeline.csv"))
    assert rows[1] == [str(iid), "2026-10-03", "Reminder", "", "",
                       "'=2+5", "Manual"]


def test_library_call_bare_and_hand_built(db, sample_project):
    iid = _timeline_invoice(db, sample_project)
    inv = wdb.get_invoice(iid)
    assert [m["channel"] for m in wdb.messages(iid)] == [
        "whatsapp", "sms"]  # oldest first
    timeline = wdb.build_timeline(
        inv, wdb.dunning_events(iid), wdb.payments(iid),
        wdb.messages(iid))
    parsed = list(csv.reader(io.StringIO(
        invoice_timeline_csv(inv, timeline))))
    assert parsed[0] == INVOICE_TIMELINE_CSV_COLUMNS
    assert len(parsed) == 6  # header + 5 events
    assert parsed[2][2] == "Reminder"
    assert parsed[2][5] == "whatsapp"
    assert parsed[2][6] == "Manual"
    # A hand-built timeline (kind fields only) works the same way:
    # a raw stage code maps to its label, an unknown channel/stage
    # passes through instead of crashing.
    bare = invoice_timeline_csv(inv, [
        {"kind": "message", "at": "2026-10-03T09:00:00+00:00",
         "channel": "sms", "stage": "day15"},
        {"kind": "message", "at": "2026-10-04T09:00:00+00:00",
         "channel": "signal", "stage": "day99"},
    ])
    parsed = list(csv.reader(io.StringIO(bare)))
    assert parsed[1:] == [
        [str(iid), "2026-10-03", "Reminder", "", "", "sms", "Day 15"],
        [str(iid), "2026-10-04", "Reminder", "", "", "signal", "day99"],
    ]
    # build_timeline without messages keeps the old three-arg shape.
    legacy = wdb.build_timeline(
        inv, wdb.dunning_events(iid), wdb.payments(iid))
    assert all(t["kind"] != "message" for t in legacy)


def test_messages_round_trip_through_record_message(db, sample_project):
    iid = _invoice(db, sample_project, 50_000, "sent")
    db.record_message(iid, "sms", "day15", "+10000000000", "SMabc")
    db.record_message(iid, "whatsapp", "manual", "+10000000000")
    rows = wdb.messages(iid)
    assert [(r["channel"], r["stage"]) for r in rows] == [
        ("sms", "day15"), ("whatsapp", "manual")]
    assert rows[0]["provider_sid"] == "SMabc"
    # The timeline carries the structured facts the CSV needs.
    inv = wdb.get_invoice(iid)
    timeline = wdb.build_timeline(
        inv, [], [], wdb.messages(iid))
    assert timeline[0] == {
        "label": "SMS reminder — Day 15",
        "at": rows[0]["sent_at"],
        "kind": "message",
        "channel": "sms",
        "stage": "day15",
        "stage_label": "Day 15",
    }


def test_messages_table_exists_on_fresh_web_db(tmp_path, monkeypatch):
    fresh = tmp_path / "fresh.db"
    monkeypatch.setenv("INVOICEGUARD_DB", str(fresh))
    wdb.init_db()
    # No core DB touched this file: the web schema alone must answer.
    assert wdb.messages(999) == []
    assert wdb.dunning_events(999) == []
