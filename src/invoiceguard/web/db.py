"""SQLite access layer for the InvoiceGuard dashboard.

Contract: reads the EXACT schema from the InvoiceGuard brief (shared with the
backend worker). The dashboard mostly reads; the two writers are the Stripe
webhook handler (paid marking) and the e-signature endpoint (contract signing).
Creates empty tables (CREATE TABLE IF NOT EXISTS) so empty states render when
the DB is fresh.

DB path: $INVOICEGUARD_DB, else ~/.invoiceguard/invoiceguard.db
Money is stored in cents; display helpers convert to dollars.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path

from ..db import backfill_paid_ledger, migrate_signatures_contract_md

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  email TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS freelancers(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  email TEXT,
  phone TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projects(
  id INTEGER PRIMARY KEY,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  title TEXT NOT NULL,
  amount_cents INTEGER NOT NULL,
  currency TEXT NOT NULL DEFAULT 'USD',
  deposit_pct REAL NOT NULL DEFAULT 50.0,
  late_fee_pct REAL NOT NULL DEFAULT 1.5,
  late_fee_grace_days INTEGER NOT NULL DEFAULT 15,
  contract_md TEXT NOT NULL,
  contract_ack INTEGER NOT NULL DEFAULT 0,
  contract_ack_at TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoices(
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id),
  kind TEXT NOT NULL,
  amount_cents INTEGER NOT NULL,
  currency TEXT NOT NULL DEFAULT 'USD',
  status TEXT NOT NULL DEFAULT 'draft',
  freelancer_id INTEGER REFERENCES freelancers(id),
  stripe_url TEXT,
  stripe_session_id TEXT,
  stripe_link_id TEXT,
  due_date TEXT,
  sent_at TEXT,
  paid_at TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dunning_events(
  id INTEGER PRIMARY KEY,
  invoice_id INTEGER NOT NULL REFERENCES invoices(id),
  stage TEXT NOT NULL,
  sent_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS message_events(
  id INTEGER PRIMARY KEY,
  invoice_id INTEGER NOT NULL REFERENCES invoices(id),
  channel TEXT NOT NULL DEFAULT 'sms',
  stage TEXT NOT NULL,
  to_addr TEXT NOT NULL,
  provider_sid TEXT,
  sent_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_message_events_invoice
  ON message_events(invoice_id, stage, channel);
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY,
  invoice_id INTEGER NOT NULL REFERENCES invoices(id),
  amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  method TEXT NOT NULL DEFAULT 'manual',
  note TEXT,
  paid_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payments_invoice
  ON payments(invoice_id);
CREATE TABLE IF NOT EXISTS signatures(
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id),
  token TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'pending',
  signer_name TEXT,
  signature_image TEXT,
  contract_md TEXT,
  contract_hash TEXT,
  signed_at TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signatures_token
  ON signatures(token);
CREATE INDEX IF NOT EXISTS idx_signatures_project
  ON signatures(project_id);
CREATE TABLE IF NOT EXISTS webhook_events(
  event_id TEXT PRIMARY KEY,
  event_type TEXT NOT NULL,
  invoice_id INTEGER REFERENCES invoices(id),
  received_at TEXT NOT NULL
);
"""

STAGE_ORDER = {"day1": 1, "day7": 2, "day15": 3}
STAGE_RANK_TO_LABEL = {v: k for k, v in STAGE_ORDER.items()}
STAGE_DISPLAY = {"day1": "Day 1", "day7": "Day 7", "day15": "Day 15"}
# Message (SMS / WhatsApp) stages: the dunning stages plus the manual
# one-off reminder `invoice notify` records.
MESSAGE_STAGE_DISPLAY = {**STAGE_DISPLAY, "manual": "Manual"}
CHANNEL_DISPLAY = {"sms": "SMS", "whatsapp": "WhatsApp"}

STATUSES = ("draft", "sent", "partially-paid", "paid", "overdue", "void")
UNPAID = ("sent", "overdue", "partially-paid")


def db_path() -> Path:
    p = os.environ.get("INVOICEGUARD_DB")
    if p:
        return Path(p).expanduser()
    return Path.home() / ".invoiceguard" / "invoiceguard.db"


def get_conn() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = get_conn()
    try:
        conn.executescript(SCHEMA)
        backfill_paid_ledger(conn)
        migrate_signatures_contract_md(conn)
        conn.commit()
    finally:
        conn.close()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today_utc() -> date:
    return datetime.now(timezone.utc).date()


def format_money(cents: int | None, currency: str = "USD") -> str:
    if cents is None:
        return "—"
    value = cents / 100
    grouped = f"{value:,.2f}"
    if (currency or "USD").upper() == "USD":
        return f"${grouped}"
    return f"{grouped} {currency}"


def _parse_day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def days_overdue(due_date: str | None, status: str) -> int:
    """Days past due for an unpaid invoice; 0 when not overdue."""
    if status not in UNPAID:
        return 0
    due = _parse_day(due_date)
    if not due:
        return 0
    delta = (today_utc() - due).days
    return delta if delta > 0 else 0


def paid_late(due_date: str | None, paid_at: str | None) -> bool:
    due = _parse_day(due_date)
    paid = _parse_day(paid_at)
    return bool(due and paid and paid > due)


def list_invoices(status: str | None = None) -> list[dict]:
    conn = get_conn()
    try:
        q = """
        SELECT i.id, i.kind, i.amount_cents, i.currency, i.status,
               i.stripe_url, i.due_date, i.sent_at, i.paid_at, i.created_at,
               i.freelancer_id,
               COALESCE((SELECT SUM(p.amount_cents) FROM payments p
                          WHERE p.invoice_id = i.id), 0) AS paid_cents,
               p.title AS project_title,
               c.name AS client_name,
               f.name AS freelancer_name,
               (SELECT MAX(CASE de.stage
                            WHEN 'day1' THEN 1
                            WHEN 'day7' THEN 2
                            WHEN 'day15' THEN 3
                            ELSE 0 END)
                  FROM dunning_events de WHERE de.invoice_id = i.id) AS stage_rank
          FROM invoices i
          JOIN projects p ON p.id = i.project_id
          JOIN clients c ON c.id = p.client_id
          LEFT JOIN freelancers f ON f.id = i.freelancer_id
        """
        params: list = []
        if status:
            q += " WHERE i.status = ?"
            params.append(status)
        q += " ORDER BY i.created_at DESC, i.id DESC"
        rows = conn.execute(q, params).fetchall()
    finally:
        conn.close()
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        rank = d.pop("stage_rank") or 0
        d["stage"] = STAGE_RANK_TO_LABEL.get(rank)  # None when no escalation yet
        d["days_overdue"] = days_overdue(d["due_date"], d["status"])
        d["paid_late"] = d["status"] == "paid" and paid_late(d["due_date"], d["paid_at"])
        d["outstanding_cents"] = d["amount_cents"] - d["paid_cents"]
        out.append(d)
    return out


def status_counts() -> dict[str, int]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM invoices GROUP BY status"
        ).fetchall()
    finally:
        conn.close()
    counts = {s: 0 for s in STATUSES}
    for r in rows:
        if r["status"] in counts:
            counts[r["status"]] = r["n"]
    return counts


def totals() -> dict:
    conn = get_conn()
    try:
        row = conn.execute(
            """
            SELECT
              COALESCE(SUM(CASE WHEN i.status IN ('sent','overdue','partially-paid')
                                THEN i.amount_cents - COALESCE(p.paid, 0) END), 0) AS outstanding,
              COALESCE(SUM(CASE WHEN i.status = 'overdue'
                                THEN i.amount_cents - COALESCE(p.paid, 0) END), 0) AS overdue,
              COALESCE((SELECT SUM(amount_cents) FROM payments), 0) AS collected,
              COUNT(DISTINCT i.currency) AS currencies
              FROM invoices i
              LEFT JOIN (SELECT invoice_id, SUM(amount_cents) AS paid
                           FROM payments GROUP BY invoice_id) p
                     ON p.invoice_id = i.id
            """
        ).fetchone()
    finally:
        conn.close()
    return dict(row)


def get_invoice(invoice_id: int) -> dict | None:
    conn = get_conn()
    try:
        row = conn.execute(
            """
            SELECT i.*,
                   COALESCE((SELECT SUM(p.amount_cents) FROM payments p
                              WHERE p.invoice_id = i.id), 0) AS paid_cents,
                   p.title AS project_title, p.amount_cents AS project_amount_cents,
                   p.currency AS project_currency, p.deposit_pct, p.late_fee_pct,
                   p.late_fee_grace_days, p.contract_ack, p.contract_ack_at,
                   c.name AS client_name, c.email AS client_email,
                   f.name AS freelancer_name,
                   (SELECT MAX(CASE de.stage
                                WHEN 'day1' THEN 1
                                WHEN 'day7' THEN 2
                                WHEN 'day15' THEN 3
                                ELSE 0 END)
                      FROM dunning_events de WHERE de.invoice_id = i.id) AS stage_rank
              FROM invoices i
              JOIN projects p ON p.id = i.project_id
              JOIN clients c ON c.id = p.client_id
              LEFT JOIN freelancers f ON f.id = i.freelancer_id
             WHERE i.id = ?
            """,
            (invoice_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    d = dict(row)
    rank = d.pop("stage_rank") or 0
    d["stage"] = STAGE_RANK_TO_LABEL.get(rank)
    d["days_overdue"] = days_overdue(d["due_date"], d["status"])
    d["paid_late"] = d["status"] == "paid" and paid_late(d["due_date"], d["paid_at"])
    d["outstanding_cents"] = d["amount_cents"] - d["paid_cents"]
    return d


def dunning_events(invoice_id: int) -> list[dict]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT stage, sent_at FROM dunning_events WHERE invoice_id = ? ORDER BY sent_at ASC",
            (invoice_id,),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def messages(invoice_id: int) -> list[dict]:
    """SMS / WhatsApp reminder ledger for one invoice, oldest first.

    Mirrors `dunning_events`: the `message_events` rows `invoice
    notify` and the day-15 SMS escalation record (see core
    `DB.messages`). The table is in the web schema too, so a fresh
    dashboard DB still answers instead of erroring.
    """
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT channel, stage, to_addr, provider_sid, sent_at "
            "FROM message_events WHERE invoice_id = ? "
            "ORDER BY sent_at ASC, id ASC",
            (invoice_id,),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def payments(invoice_id: int) -> list[dict]:
    """Payment ledger for one invoice, oldest first."""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT amount_cents, method, note, paid_at FROM payments "
            "WHERE invoice_id = ? ORDER BY paid_at ASC, id ASC",
            (invoice_id,),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def build_timeline(inv: dict, events: list[dict],
                   payments: list[dict] | tuple = (),
                   messages: list[dict] | tuple = ()) -> list[dict]:
    """Chronological timeline: contract ack → sent → payments → dunning
    stages → SMS / WhatsApp reminders → paid.

    Each event carries the ``label`` / ``at`` the detail page prints,
    plus the structured facts the timeline CSV export needs: ``kind``
    (``contract_ack`` / ``sent`` / ``payment`` / ``dunning`` /
    ``message`` / ``paid``), the payment ``amount_cents`` and
    ``method`` on payment rows, the dunning ``stage`` (raw code, e.g.
    ``day7``) with its ``stage_label`` (``Day 7``) on escalation rows,
    and the message ``channel`` (raw code, e.g. ``sms``) with its
    ``stage`` and ``stage_label`` (``Day 15`` / ``Manual``) on
    reminder rows. The page ignores the extra keys.
    """
    tl: list[dict] = []
    if inv.get("contract_ack") and inv.get("contract_ack_at"):
        tl.append({"label": "Contract acknowledged",
                   "at": inv["contract_ack_at"], "kind": "contract_ack"})
    if inv.get("sent_at"):
        tl.append({"label": "Invoice sent", "at": inv["sent_at"],
                   "kind": "sent"})
    for p in payments:
        label = (
            f"Payment received — {format_money(p['amount_cents'], inv.get('currency', 'USD'))}"
        )
        if p.get("method") and p["method"] != "manual":
            label += f" ({p['method']})"
        tl.append({"label": label, "at": p["paid_at"], "kind": "payment",
                   "amount_cents": p["amount_cents"],
                   "method": p.get("method") or ""})
    for e in events:
        tl.append(
            {
                "label": f"Escalation — {STAGE_DISPLAY.get(e['stage'], e['stage'])} notice",
                "at": e["sent_at"],
                "kind": "dunning",
                "stage": e["stage"],
                "stage_label": STAGE_DISPLAY.get(e["stage"], e["stage"]),
            }
        )
    for m in messages:
        channel = CHANNEL_DISPLAY.get(m["channel"], m["channel"])
        stage_label = MESSAGE_STAGE_DISPLAY.get(m["stage"], m["stage"])
        tl.append(
            {
                "label": f"{channel} reminder — {stage_label}",
                "at": m["sent_at"],
                "kind": "message",
                "channel": m["channel"],
                "stage": m["stage"],
                "stage_label": stage_label,
            }
        )
    if inv.get("paid_at"):
        tl.append({"label": "Paid", "at": inv["paid_at"], "kind": "paid"})
    tl.sort(key=lambda e: e["at"] or "")
    return tl


# -- webhook idempotency ----------------------------------------------
def webhook_event_seen(event_id: str) -> bool:
    """True if this Stripe event id was already processed by the web app.

    Mirrors the core DB helper the standalone handler uses: Stripe
    delivers events at least once, so the served endpoint drops a
    redelivery of an already-processed event instead of applying it
    twice (a replayed partial-payment event must never record the same
    payment again and flip an invoice to fully-paid early).
    """
    conn = get_conn()
    try:
        return conn.execute(
            "SELECT 1 FROM webhook_events WHERE event_id = ?",
            (event_id,),
        ).fetchone() is not None
    finally:
        conn.close()


def webhook_event_invoice(event_id: str) -> int | None:
    """Invoice id recorded for an already-processed event, or None."""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT invoice_id FROM webhook_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        return row["invoice_id"] if row else None
    finally:
        conn.close()


def mark_webhook_event_processed(event_id: str, event_type: str,
                                 invoice_id: int | None = None) -> None:
    """Record that a Stripe event id was handled. Idempotent."""
    conn = get_conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO webhook_events"
            "(event_id, event_type, invoice_id, received_at) "
            "VALUES (?, ?, ?, ?)",
            (event_id, event_type, invoice_id, now_iso()),
        )
        conn.commit()
    finally:
        conn.close()


def mark_invoice_paid(stripe_session_id: str, invoice_id_hint: int | None = None,
                      amount_cents: int | None = None) -> int | None:
    """Mark the invoice for a completed checkout session as paid.

    Looks up by explicit metadata invoice id first, then by stripe_session_id
    column. Records the payment in the ledger (method 'stripe') — the amount
    defaults to the full outstanding balance when the session does not report
    one. Void invoices are ignored (None): void is terminal elsewhere too
    (the core record_payment() refuses to book payments on void invoices),
    so a late or stray webhook must not resurrect a voided invoice.
    Returns the invoice id marked, or None when nothing matched.

    Idempotent per checkout session: if the ledger already holds a
    payment recorded for this session id, the call is a no-op that
    returns the invoice id — a redelivered event (or a second, distinct
    event for the same session, e.g. async_payment_succeeded following
    a completed event that already carried the money) can never record
    the same session's payment twice.
    """
    conn = get_conn()
    try:
        # Serialize the read-check-write against concurrent deliveries
        # of the same event/session: BEGIN IMMEDIATE takes the write
        # lock up front, so the session-dedupe check below cannot be
        # raced by a second connection doing the same check.
        conn.execute("BEGIN IMMEDIATE")
        target: int | None = None
        if invoice_id_hint is not None:
            row = conn.execute(
                "SELECT id, status FROM invoices WHERE id = ?", (invoice_id_hint,)
            ).fetchone()
            if row:
                target = row["id"]
        if target is None and stripe_session_id:
            # Fallback: match a previously recorded checkout SESSION id.
            # Only cs_ values can be session ids — the column held
            # payment-link ids (plink_...) on invoices created before
            # v0.41.0, and those must never satisfy this lookup.
            if stripe_session_id.startswith("cs_"):
                row = conn.execute(
                    "SELECT id FROM invoices WHERE stripe_session_id = ?",
                    (stripe_session_id,),
                ).fetchone()
                if row:
                    target = row["id"]
        if target is None:
            return None
        inv = conn.execute(
            "SELECT id, amount_cents, status, paid_at FROM invoices WHERE id = ?",
            (target,),
        ).fetchone()
        if inv["status"] == "paid":
            return target  # idempotent: already fully paid
        if inv["status"] == "void":
            return None  # void is terminal: a payment must not resurrect
                         # a voided invoice
        if stripe_session_id:
            dup = conn.execute(
                "SELECT 1 FROM payments WHERE invoice_id = ? AND note = ?",
                (target, f"stripe session {stripe_session_id}"),
            ).fetchone()
            if dup:
                return target  # this session already recorded its payment
        already = conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM payments "
            "WHERE invoice_id = ?",
            (target,),
        ).fetchone()[0]
        outstanding = inv["amount_cents"] - int(already)
        if amount_cents is None:
            amount = outstanding
        else:
            amount = max(0, min(amount_cents, outstanding))
        if amount > 0:
            conn.execute(
                "INSERT INTO payments(invoice_id, amount_cents, method, note, "
                "paid_at) VALUES (?, ?, 'stripe', ?, ?)",
                (target, amount, f"stripe session {stripe_session_id}",
                 now_iso()),
            )
        if amount >= outstanding:
            conn.execute(
                "UPDATE invoices SET status = 'paid', paid_at = ?, "
                "stripe_session_id = ? WHERE id = ?",
                (now_iso(), stripe_session_id, target),
            )
        else:
            conn.execute(
                "UPDATE invoices SET status = 'partially-paid', "
                "stripe_session_id = ? WHERE id = ?",
                (stripe_session_id, target),
            )
        conn.commit()
        return target
    finally:
        conn.close()


# -- e-signatures -----------------------------------------------------
def get_signature_request(token: str) -> dict | None:
    """Signature request row (with project + client names) by token."""
    conn = get_conn()
    try:
        row = conn.execute(
            """SELECT s.*, p.title AS project_title,
                      COALESCE(s.contract_md, p.contract_md) AS contract_md,
                      c.name AS client_name, c.email AS client_email
               FROM signatures s
               JOIN projects p ON p.id = s.project_id
               JOIN clients c ON c.id = p.client_id
               WHERE s.token = ?""",
            (token,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def sign_contract(token: str, signer_name: str,
                  signature_image: str) -> dict:
    """Record a signature on the web signing page.

    Same semantics as the core DB method: validates the pending request,
    stores name + drawn image + SHA-256 of the frozen contract snapshot
    (what the client actually saw — tamper evidence), and flips the
    project's contract_ack. Rows created before v0.8.3 have no snapshot
    and fall back to the current project text. Raises ValueError on
    unknown/used token or invalid input.
    """
    signer_name = (signer_name or "").strip()
    if not signer_name:
        raise ValueError("signer name is required")
    if not signature_image or not signature_image.startswith("data:image/"):
        raise ValueError("a drawn signature is required")
    if len(signature_image) > 1_000_000:
        raise ValueError("signature image is too large")
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT s.*, p.contract_md AS live_contract_md "
            "FROM signatures s "
            "JOIN projects p ON p.id = s.project_id "
            "WHERE s.token = ?",
            (token,),
        ).fetchone()
        if not row:
            raise ValueError("signature request not found or expired")
        if row["status"] != "pending":
            raise ValueError("this signature request was already used")
        # Hash the frozen snapshot the client saw, not the live project
        # text (which may have been edited after the link was created).
        signed_text = row["contract_md"] or row["live_contract_md"]
        contract_hash = hashlib.sha256(
            signed_text.encode("utf-8")).hexdigest()
        signed_at = now_iso()
        # Atomic single-use enforcement: the UPDATE itself re-tests
        # status='pending', so two concurrent submissions on the same
        # link cannot both succeed — the loser's UPDATE matches no row
        # (rowcount 0) and is rejected as already used, instead of
        # silently overwriting the winner's signer record.
        cur = conn.execute(
            "UPDATE signatures SET status = 'signed', signer_name = ?, "
            "signature_image = ?, contract_hash = ?, signed_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (signer_name, signature_image, contract_hash, signed_at,
             row["id"]),
        )
        if cur.rowcount != 1:
            raise ValueError("this signature request was already used")
        conn.execute(
            "UPDATE projects SET contract_ack = 1, contract_ack_at = ? "
            "WHERE id = ?",
            (signed_at, row["project_id"]),
        )
        conn.commit()
        return {
            "project_id": row["project_id"],
            "signer_name": signer_name,
            "contract_hash": contract_hash,
            "signed_at": signed_at,
        }
    finally:
        conn.close()
