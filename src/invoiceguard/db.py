"""SQLite persistence.

THIS SCHEMA IS THE CONTRACT shared with the dashboard app — do not
change column names or types without coordinating with the dashboard
worker. Additive migrations only.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import hashlib
import secrets

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT,
    phone TEXT,
    created_at TEXT NOT NULL,
    dunning_day1 INTEGER,
    dunning_day7 INTEGER,
    dunning_day15 INTEGER
);
CREATE TABLE IF NOT EXISTS freelancers(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT,
    phone TEXT,
    split_pct REAL,
    payout_cadence TEXT,
    payout_day INTEGER,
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
CREATE TABLE IF NOT EXISTS payments(
    id INTEGER PRIMARY KEY,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    method TEXT NOT NULL DEFAULT 'manual',
    note TEXT,
    paid_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_invoices_status_due
    ON invoices(status, due_date);
CREATE INDEX IF NOT EXISTS idx_dunning_invoice_stage
    ON dunning_events(invoice_id, stage);
CREATE INDEX IF NOT EXISTS idx_payments_invoice
    ON payments(invoice_id);
CREATE TABLE IF NOT EXISTS payouts(
    id INTEGER PRIMARY KEY,
    freelancer_id INTEGER NOT NULL REFERENCES freelancers(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    currency TEXT NOT NULL DEFAULT 'USD',
    method TEXT,
    note TEXT,
    paid_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payouts_freelancer
    ON payouts(freelancer_id);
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
CREATE TABLE IF NOT EXISTS webhook_events(
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    invoice_id INTEGER REFERENCES invoices(id),
    received_at TEXT NOT NULL
);
"""


def migrate_clients_phone(conn: sqlite3.Connection) -> None:
    """Additive migration: clients.phone (added in v0.5.0).

    CREATE TABLE IF NOT EXISTS never alters an existing table, so
    databases created before v0.5.0 get the column here. Idempotent —
    safe to call on every connect.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(clients)")}
    if "phone" not in cols:
        conn.execute("ALTER TABLE clients ADD COLUMN phone TEXT")
        conn.commit()


# Global dunning stage defaults (days overdue). Also the baseline for
# per-client policies: a NULL override falls back to these. Duplicated
# here (rather than imported from dunning) because dunning imports db.
DUNNING_STAGES = ("day1", "day7", "day15")
DEFAULT_DUNNING_THRESHOLDS = {"day1": 1, "day7": 7, "day15": 15}


def migrate_clients_dunning_policy(conn: sqlite3.Connection) -> None:
    """Additive migration: per-client dunning policy columns (v0.7.0).

    dunning_dayN holds the custom days-overdue threshold for that stage:
    NULL = global default, 0 = stage disabled for this client. Databases
    created before v0.7.0 get the columns here. Idempotent — safe to
    call on every connect.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(clients)")}
    for col in ("dunning_day1", "dunning_day7", "dunning_day15"):
        if col not in cols:
            conn.execute(f"ALTER TABLE clients ADD COLUMN {col} INTEGER")
            conn.commit()


def migrate_invoices_freelancer_id(conn: sqlite3.Connection) -> None:
    """Additive migration: invoices.freelancer_id (agency mode, v0.8.0).

    NULL = unattributed (invoices created before v0.8.0, or never
    assigned). Databases created before v0.8.0 get the column here.
    Idempotent — safe to call on every connect.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(invoices)")}
    if "freelancer_id" not in cols:
        conn.execute(
            "ALTER TABLE invoices ADD COLUMN freelancer_id INTEGER "
            "REFERENCES freelancers(id)")
        conn.commit()


def migrate_signatures_contract_md(conn: sqlite3.Connection) -> None:
    """Additive migration: signatures.contract_md (frozen contract snapshot, v0.8.3).

    The signing page renders the contract text the client actually saw,
    and the SHA-256 tamper-evidence hash covers that frozen snapshot —
    not the (possibly later-edited) live project text. Databases created
    before v0.8.3 get the column here; rows created before the column
    existed fall back to the current project text. Idempotent — safe to
    call on every connect.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(signatures)")}
    if "contract_md" not in cols:
        conn.execute("ALTER TABLE signatures ADD COLUMN contract_md TEXT")
        conn.commit()


def migrate_invoices_stripe_link_id(conn: sqlite3.Connection) -> None:
    """Additive migration: invoices.stripe_link_id (v0.41.0).

    Before v0.41.0 the CLI stored the Stripe Payment Link id (plink_...)
    in invoices.stripe_session_id, a column whose readers expect a
    checkout session id (cs_...) — so the web webhook's session-id
    fallback lookup could never match a CLI-created invoice. The link
    id now lives in its own column and stripe_session_id holds session
    ids only. Existing plink_ values stay where they are (history);
    the fallback lookup only ever matches cs_ values. Idempotent —
    safe to call on every connect.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(invoices)")}
    if "stripe_link_id" not in cols:
        conn.execute("ALTER TABLE invoices ADD COLUMN stripe_link_id TEXT")
        conn.commit()


def migrate_payouts(conn: sqlite3.Connection) -> None:
    """Additive migration: payouts table (agency-mode payout ledger, v0.10.0).

    The payouts table is part of SCHEMA, and CREATE TABLE IF NOT EXISTS
    never alters an existing database, so databases created before
    v0.10.0 get the table here. Idempotent — safe to call on every
    connect.
    """
    conn.execute(
        """CREATE TABLE IF NOT EXISTS payouts(
        id INTEGER PRIMARY KEY,
        freelancer_id INTEGER NOT NULL REFERENCES freelancers(id),
        amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
        currency TEXT NOT NULL DEFAULT 'USD',
        method TEXT,
        note TEXT,
        paid_at TEXT NOT NULL,
        created_at TEXT NOT NULL
    )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_payouts_freelancer "
        "ON payouts(freelancer_id)"
    )
    conn.commit()


def migrate_freelancers_split_pct(conn: sqlite3.Connection) -> None:
    """Additive migration: freelancers.split_pct (v0.11.0).

    Records the freelancer's revenue-split percentage of collected
    earnings the agency intends to pay them (NULL = no split set —
    the freelancer is billed/collected bookkeeping only).
    Idempotent — safe to call on every connect.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(freelancers)")}
    if "split_pct" not in cols:
        conn.execute("ALTER TABLE freelancers ADD COLUMN split_pct REAL")
        conn.commit()


def migrate_freelancers_payout_schedule(conn: sqlite3.Connection) -> None:
    """Additive migration: freelancers.payout_cadence/payout_day (v0.15.0).

    Records the freelancer's payout schedule — cadence 'weekly'
    (payout_day = ISO weekday 1-7, Monday-Sunday) or 'monthly'
    (payout_day = day of month 1-31, clamped to the month's last day) —
    or NULL/NULL when no schedule is set. Idempotent — safe to call
    on every connect.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(freelancers)")}
    if "payout_cadence" not in cols:
        conn.execute("ALTER TABLE freelancers ADD COLUMN payout_cadence TEXT")
    if "payout_day" not in cols:
        conn.execute("ALTER TABLE freelancers ADD COLUMN payout_day INTEGER")
    conn.commit()


def resolve_dunning_policy(row) -> dict:
    """Resolved dunning thresholds for a client-like row.

    Returns {stage: threshold_days | None}; None means the stage is
    disabled for this client. A NULL column falls back to the global
    default; 0 disables the stage; a positive int is a custom threshold.
    """
    out = {}
    for s in DUNNING_STAGES:
        v = row["dunning_" + s] if row is not None else None
        if v is None:
            out[s] = DEFAULT_DUNNING_THRESHOLDS[s]
        elif int(v) <= 0:
            out[s] = None
        else:
            out[s] = int(v)
    return out


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def backfill_paid_ledger(conn: sqlite3.Connection) -> None:
    """Ledger backfill for invoices marked paid before payments existed.

    Inserts one 'manual' payment row per paid invoice that has no payment
    rows yet, for the full invoice amount dated at paid_at. Idempotent —
    the NOT EXISTS guard means it only ever fills gaps, so it is safe to
    call on every connect.
    """
    conn.execute(
        """
        INSERT INTO payments(invoice_id, amount_cents, method, note, paid_at)
        SELECT i.id, i.amount_cents, 'manual',
               'backfill: invoice was already paid before the ledger existed',
               COALESCE(i.paid_at, i.created_at)
          FROM invoices i
         WHERE i.status = 'paid'
           AND NOT EXISTS (SELECT 1 FROM payments p
                            WHERE p.invoice_id = i.id)
        """
    )
    conn.commit()


def pct_of_cents(cents: int, pct: float) -> int:
    """pct% of a cents amount, rounded half-up to the cent.

    The project's money convention (see also `_amount_to_cents` in
    cli.py): Decimal arithmetic, never float, so 70% of 90_000 cents
    is exactly 63_000 and sub-cent remainders round half-up.
    """
    return int((Decimal(cents) * Decimal(str(pct)) / 100).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP))


def _validate_split_pct(split_pct: float | None) -> None:
    """Guard a revenue-split percentage: None (unset) or 0-100."""
    if split_pct is None:
        return
    if not 0 <= split_pct <= 100:
        raise ValueError(
            f"split_pct must be between 0 and 100 (got {split_pct})")


def _validate_payout_schedule(cadence: str | None,
                              day: int | None) -> None:
    """Guard a payout schedule: None/None (unset), or a cadence with a
    day in range — weekly 1-7 (ISO weekday, Monday-Sunday), monthly
    1-31 (day of month, clamped to the month's last day at use)."""
    if cadence is None:
        if day is not None:
            raise ValueError(
                "payout_day requires a payout_cadence (got "
                f"day {day} with no cadence)")
        return
    if cadence not in ("weekly", "monthly"):
        raise ValueError(
            f"payout_cadence must be 'weekly' or 'monthly' "
            f"(got {cadence!r})")
    top = 7 if cadence == "weekly" else 31
    if day is None or not 1 <= day <= top:
        raise ValueError(
            f"payout_day for a {cadence} schedule must be between 1 "
            f"and {top} (got {day})")


class DB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        migrate_clients_phone(self.conn)
        migrate_clients_dunning_policy(self.conn)
        migrate_invoices_freelancer_id(self.conn)
        migrate_invoices_stripe_link_id(self.conn)
        migrate_signatures_contract_md(self.conn)
        migrate_payouts(self.conn)
        migrate_freelancers_split_pct(self.conn)
        migrate_freelancers_payout_schedule(self.conn)
        backfill_paid_ledger(self.conn)

    # -- clients -----------------------------------------------------
    def add_client(self, name: str, email: str | None = None,
                   phone: str | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO clients(name, email, phone, created_at) "
            "VALUES (?, ?, ?, ?)",
            (name, email, phone, now_iso()),
        )
        self.conn.commit()
        return cur.lastrowid

    def set_client_phone(self, client_id: int, phone: str | None) -> None:
        self.conn.execute(
            "UPDATE clients SET phone = ? WHERE id = ?",
            (phone, client_id),
        )
        self.conn.commit()

    def set_client_email(self, client_id: int, email: str | None) -> None:
        self.conn.execute(
            "UPDATE clients SET email = ? WHERE id = ?",
            (email, client_id),
        )
        self.conn.commit()

    def set_client_dunning_policy(self, client_id: int,
                                  day1: int | None = None,
                                  day7: int | None = None,
                                  day15: int | None = None) -> dict:
        """Set per-client dunning stage thresholds (agency mode).

        Each value: positive int = custom days-overdue threshold for the
        stage, 0 = stage disabled for this client, None = leave unchanged.
        Raises ValueError when the client is missing, a value is not a
        non-negative integer, or the enabled stages would break escalation
        order (day1 -> day7 -> day15 must stay ascending). Returns the
        resolved policy dict ({stage: threshold | None}).
        """
        client = self.get_client(client_id)
        if not client:
            raise ValueError(f"no client #{client_id}")
        updates: dict[str, int] = {}
        for stage, value in (("day1", day1), ("day7", day7),
                             ("day15", day15)):
            if value is None:
                continue
            try:
                ivalue = int(value)
            except (TypeError, ValueError):
                raise ValueError(
                    f"dunning threshold for {stage} must be a whole "
                    f"number of days (0 disables the stage)") from None
            if ivalue < 0:
                raise ValueError(
                    f"dunning threshold for {stage} must be >= 0 "
                    f"(0 disables the stage)")
            updates["dunning_" + stage] = ivalue
        # Validate on the merged candidate BEFORE writing anything.
        candidate = dict(client)
        candidate.update(updates)
        resolved = resolve_dunning_policy(candidate)
        enabled = [(s, t) for s, t in resolved.items() if t is not None]
        for (s1, t1), (s2, t2) in zip(enabled, enabled[1:]):
            if t1 > t2:
                raise ValueError(
                    f"dunning escalation must stay day1 -> day7 -> day15 "
                    f"(got {s2}={t2} before {s1}={t1})")
        if updates:
            sets = ", ".join(f"{k} = ?" for k in updates)
            self.conn.execute(
                f"UPDATE clients SET {sets} WHERE id = ?",
                (*updates.values(), client_id),
            )
            self.conn.commit()
        return resolved

    def reset_client_dunning_policy(self, client_id: int) -> dict:
        """Clear a client's dunning overrides back to the global defaults."""
        if not self.get_client(client_id):
            raise ValueError(f"no client #{client_id}")
        self.conn.execute(
            "UPDATE clients SET dunning_day1 = NULL, dunning_day7 = NULL, "
            "dunning_day15 = NULL WHERE id = ?",
            (client_id,),
        )
        self.conn.commit()
        return resolve_dunning_policy(self.get_client(client_id))

    def get_client(self, client_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM clients WHERE id = ?", (client_id,)
        ).fetchone()

    def list_clients(self, has_email: bool | None = None,
                     custom_dunning: bool | None = None,
                     has_phone: bool | None = None
                     ) -> list[sqlite3.Row]:
        """Clients in id order, optionally filtered.

        ``has_email`` restricts to clients with a usable email
        address (True) or without one (False — NULL or blank; those
        clients are skipped by dunning); ``custom_dunning``
        restricts to clients carrying at least one per-client
        dunning-policy override (True, a disabled stage counts) or
        on the global defaults throughout (False); ``has_phone``
        restricts to clients with a usable phone number (True) or
        without one (False — NULL or blank; SMS/WhatsApp notify
        cannot reach those). Filters combine (AND).
        """
        clauses = []
        if has_email is not None:
            usable = "(email IS NOT NULL AND TRIM(email) <> '')"
            clauses.append(usable if has_email else f"NOT {usable}")
        if has_phone is not None:
            reachable = "(phone IS NOT NULL AND TRIM(phone) <> '')"
            clauses.append(reachable if has_phone
                           else f"NOT {reachable}")
        if custom_dunning is not None:
            override = ("(dunning_day1 IS NOT NULL OR "
                        "dunning_day7 IS NOT NULL OR "
                        "dunning_day15 IS NOT NULL)")
            clauses.append(override if custom_dunning
                           else f"NOT {override}")
        q = "SELECT * FROM clients"
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY id"
        return self.conn.execute(q).fetchall()

    # -- freelancers (agency mode) ---------------------------------
    def add_freelancer(self, name: str, email: str | None = None,
                       phone: str | None = None,
                       split_pct: float | None = None,
                       payout_cadence: str | None = None,
                       payout_day: int | None = None) -> int:
        """Add a freelancer (team member) to the agency roster.

        split_pct, when given, is the freelancer's revenue-split
        percentage of collected earnings (0-100); None means no split
        is set and the freelancer is earnings bookkeeping only.
        payout_cadence/payout_day, when given, are the freelancer's
        payout schedule ('weekly' + ISO weekday 1-7, or 'monthly' +
        day of month 1-31); None/None means no schedule is set.
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("freelancer name is required")
        _validate_split_pct(split_pct)
        _validate_payout_schedule(payout_cadence, payout_day)
        cur = self.conn.execute(
            "INSERT INTO freelancers(name, email, phone, split_pct, "
            "payout_cadence, payout_day, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, email, phone, split_pct, payout_cadence, payout_day,
             now_iso()),
        )
        self.conn.commit()
        return cur.lastrowid

    def get_freelancer(self, freelancer_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM freelancers WHERE id = ?", (freelancer_id,)
        ).fetchone()

    def list_freelancers(self, has_email: bool | None = None,
                         has_schedule: bool | None = None,
                         has_phone: bool | None = None,
                         has_split: bool | None = None
                         ) -> list[sqlite3.Row]:
        """Freelancers in id order, optionally filtered.

        ``has_email`` restricts to freelancers with a usable email
        address (True) or without one (False — NULL or blank);
        ``has_schedule`` restricts to freelancers with a payout
        schedule set (True) or without one (False — those never
        appear in a pay run until a schedule is set); ``has_phone``
        restricts to freelancers with a usable phone number (True)
        or without one (False — NULL or blank); ``has_split``
        restricts to freelancers with a revenue split set (True —
        a 0% split counts, it is set) or without one (False —
        those are skipped by `payout settle` and never get a
        suggested payout). Filters combine (AND).
        """
        clauses = []
        if has_email is not None:
            usable = "(email IS NOT NULL AND TRIM(email) <> '')"
            clauses.append(usable if has_email else f"NOT {usable}")
        if has_phone is not None:
            reachable = "(phone IS NOT NULL AND TRIM(phone) <> '')"
            clauses.append(reachable if has_phone
                           else f"NOT {reachable}")
        if has_schedule is not None:
            scheduled = "(payout_cadence IS NOT NULL)"
            clauses.append(scheduled if has_schedule
                           else f"NOT {scheduled}")
        if has_split is not None:
            split_set = "(split_pct IS NOT NULL)"
            clauses.append(split_set if has_split
                           else f"NOT {split_set}")
        q = "SELECT * FROM freelancers"
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY id"
        return self.conn.execute(q).fetchall()

    def set_freelancer_email(self, freelancer_id: int,
                             email: str | None) -> None:
        self.conn.execute(
            "UPDATE freelancers SET email = ? WHERE id = ?",
            (email, freelancer_id),
        )
        self.conn.commit()

    def set_freelancer_phone(self, freelancer_id: int,
                             phone: str | None) -> None:
        self.conn.execute(
            "UPDATE freelancers SET phone = ? WHERE id = ?",
            (phone, freelancer_id),
        )
        self.conn.commit()

    def set_freelancer_split(self, freelancer_id: int,
                             split_pct: float) -> None:
        """Set a freelancer's revenue-split percentage (0-100).

        Raises ValueError when the split is out of range or the
        freelancer does not exist.
        """
        _validate_split_pct(split_pct)
        if not self.get_freelancer(freelancer_id):
            raise ValueError(f"no freelancer #{freelancer_id}")
        self.conn.execute(
            "UPDATE freelancers SET split_pct = ? WHERE id = ?",
            (split_pct, freelancer_id),
        )
        self.conn.commit()

    def set_freelancer_schedule(self, freelancer_id: int,
                                cadence: str | None,
                                day: int | None) -> None:
        """Set (or, with cadence None, clear) a freelancer's payout
        schedule. Validated before anything is written.

        Raises ValueError when the schedule is invalid or the
        freelancer does not exist.
        """
        _validate_payout_schedule(cadence, day)
        if not self.get_freelancer(freelancer_id):
            raise ValueError(f"no freelancer #{freelancer_id}")
        self.conn.execute(
            "UPDATE freelancers SET payout_cadence = ?, payout_day = ? "
            "WHERE id = ?",
            (cadence, day, freelancer_id),
        )
        self.conn.commit()

    def assign_invoice_freelancer(self, invoice_id: int,
                                 freelancer_id: int | None) -> None:
        """Attribute an invoice to a freelancer (or None to clear it).

        Attribution is bookkeeping only: it never changes dunning,
        payments, or invoice status. Raises ValueError when the invoice
        or the freelancer does not exist.
        """
        inv = self.get_invoice(invoice_id)
        if not inv:
            raise ValueError(f"no invoice #{invoice_id}")
        if freelancer_id is not None and not self.get_freelancer(
                freelancer_id):
            raise ValueError(f"no freelancer #{freelancer_id}")
        self.conn.execute(
            "UPDATE invoices SET freelancer_id = ? WHERE id = ?",
            (freelancer_id, invoice_id),
        )
        self.conn.commit()

    # -- projects ----------------------------------------------------
    def add_project(self, client_id: int, title: str, amount_cents: int,
                    currency: str = "USD", deposit_pct: float = 50.0,
                    late_fee_pct: float = 1.5, late_fee_grace_days: int = 15,
                    contract_md: str = "") -> int:
        cur = self.conn.execute(
            """INSERT INTO projects(client_id, title, amount_cents, currency,
               deposit_pct, late_fee_pct, late_fee_grace_days, contract_md,
               created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (client_id, title, amount_cents, currency, deposit_pct,
             late_fee_pct, late_fee_grace_days, contract_md, now_iso()),
        )
        self.conn.commit()
        return cur.lastrowid

    def get_project(self, project_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()

    def list_projects(self, client_id: int | None = None,
                      contract_ack: bool | None = None,
                      currency: str | None = None,
                      signed: bool | None = None
                      ) -> list[sqlite3.Row]:
        """Projects in id order, optionally filtered.

        ``client_id`` restricts to one client's projects;
        ``contract_ack`` restricts to acknowledged (True) or
        unacknowledged (False) contracts; ``currency`` restricts to
        one project currency code (case-insensitive, surrounding
        space ignored, a blank code is no restriction — the same
        discipline ``list_invoices`` uses); ``signed`` restricts to
        projects with a recorded e-signature (True) or without one
        (False — no signature row, or only a pending signing link;
        an acknowledged-but-unsigned contract counts as unsigned,
        exactly as `project sign-status` sees it). Filters combine
        (AND). Each row also carries ``client_name``.
        """
        q = ("""SELECT p.*, c.name AS client_name
                FROM projects p JOIN clients c ON c.id = p.client_id""")
        clauses, args = [], []
        if client_id is not None:
            clauses.append("p.client_id = ?")
            args.append(client_id)
        if contract_ack is not None:
            clauses.append("p.contract_ack = ?")
            args.append(1 if contract_ack else 0)
        code = (currency or "").strip().upper()
        if code:
            clauses.append("UPPER(p.currency) = ?")
            args.append(code)
        if signed is not None:
            has_signature = ("EXISTS (SELECT 1 FROM signatures sig "
                             "WHERE sig.project_id = p.id "
                             "AND sig.status = 'signed')")
            clauses.append(has_signature if signed
                           else f"NOT {has_signature}")
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY p.id"
        return self.conn.execute(q, args).fetchall()

    def ack_contract(self, project_id: int) -> None:
        self.conn.execute(
            "UPDATE projects SET contract_ack = 1, contract_ack_at = ? "
            "WHERE id = ?",
            (now_iso(), project_id),
        )
        self.conn.commit()

    # -- e-signatures ------------------------------------------------
    def create_signature_request(self, project_id: int) -> str:
        """Create (or reuse) a pending signature-request token for a project.

        Returns the token. Only one pending request per project: if one
        already exists its token is returned, so re-running the command
        doesn't orphan old links.

        The project's contract text is frozen into the row at creation
        time: the signing page renders this snapshot and the signature
        hash covers it, so later contract edits can't change what the
        client actually signed.
        """
        proj = self.get_project(project_id)
        if not proj:
            raise ValueError(f"no project #{project_id}")
        row = self.conn.execute(
            "SELECT token FROM signatures WHERE project_id = ? "
            "AND status = 'pending' ORDER BY id DESC LIMIT 1",
            (project_id,),
        ).fetchone()
        if row:
            return row["token"]
        token = secrets.token_urlsafe(32)
        self.conn.execute(
            "INSERT INTO signatures(project_id, token, status, created_at, "
            "contract_md) VALUES (?, ?, 'pending', ?, ?)",
            (project_id, token, now_iso(), proj["contract_md"]),
        )
        self.conn.commit()
        return token

    def get_signature_by_token(self, token: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM signatures WHERE token = ?", (token,)
        ).fetchone()
        return dict(row) if row else None

    def get_signature_for_project(self, project_id: int) -> dict | None:
        """Latest signature record (signed first, then pending) for a project."""
        row = self.conn.execute(
            "SELECT * FROM signatures WHERE project_id = ? "
            "ORDER BY CASE status WHEN 'signed' THEN 0 ELSE 1 END, id DESC "
            "LIMIT 1",
            (project_id,),
        ).fetchone()
        return dict(row) if row else None

    def sign_contract(self, token: str, signer_name: str,
                      signature_image: str) -> dict:
        """Record a signature against the pending request identified by token.

        Stores the signer's typed name, the drawn-signature image (data URL),
        and the SHA-256 of the contract text the client actually signed
        (tamper evidence: proves *what* was signed). The hashed text is the
        frozen snapshot stored on the signature request at creation time —
        rows created before v0.8.3 have no snapshot and fall back to the
        current project text. Also flips the project's contract_ack to 1 —
        a signed contract IS the acknowledgment.

        Raises ValueError on unknown/used token or invalid input.
        """
        req = self.get_signature_by_token(token)
        if not req:
            raise ValueError("signature request not found or expired")
        if req["status"] != "pending":
            raise ValueError("this signature request was already used")
        signer_name = (signer_name or "").strip()
        if not signer_name:
            raise ValueError("signer name is required")
        if not signature_image or not signature_image.startswith(
                "data:image/"):
            raise ValueError("a drawn signature is required")
        if len(signature_image) > 1_000_000:
            raise ValueError("signature image is too large")
        proj = self.get_project(req["project_id"])
        # Hash the frozen snapshot the client saw, not the live project
        # text (which may have been edited after the link was created).
        signed_text = req.get("contract_md") or proj["contract_md"]
        contract_hash = hashlib.sha256(
            signed_text.encode("utf-8")).hexdigest()
        signed_at = now_iso()
        # Atomic single-use enforcement: the UPDATE itself re-tests
        # status='pending', so two concurrent submissions on the same
        # link cannot both succeed — the loser's UPDATE matches no row
        # (rowcount 0) and is rejected as already used, instead of
        # silently overwriting the winner's signer record.
        cur = self.conn.execute(
            "UPDATE signatures SET status = 'signed', signer_name = ?, "
            "signature_image = ?, contract_hash = ?, signed_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (signer_name, signature_image, contract_hash, signed_at,
             req["id"]),
        )
        if cur.rowcount != 1:
            raise ValueError("this signature request was already used")
        self.conn.execute(
            "UPDATE projects SET contract_ack = 1, contract_ack_at = ? "
            "WHERE id = ?",
            (signed_at, req["project_id"]),
        )
        self.conn.commit()
        return {
            "project_id": req["project_id"],
            "signer_name": signer_name,
            "contract_hash": contract_hash,
            "signed_at": signed_at,
        }

    # -- invoices ----------------------------------------------------
    def add_invoice(self, project_id: int, kind: str, amount_cents: int,
                    currency: str = "USD", status: str = "draft",
                    due_date: str | None = None) -> int:
        cur = self.conn.execute(
            """INSERT INTO invoices(project_id, kind, amount_cents, currency,
               status, due_date, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (project_id, kind, amount_cents, currency, status, due_date,
             now_iso()),
        )
        self.conn.commit()
        return cur.lastrowid

    def get_invoice(self, invoice_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM invoices WHERE id = ?", (invoice_id,)
        ).fetchone()

    def list_invoices(self, status: str | None = None,
                      client_id: int | None = None,
                      project_id: int | None = None,
                      freelancer_id: int | None = None,
                      currency: str | None = None,
                      kind: str | None = None,
                      assigned: bool | None = None
                      ) -> list[sqlite3.Row]:
        """Invoices in id order, optionally filtered.

        ``status`` matches the stored status exactly; ``client_id``
        restricts to that client's projects, ``project_id`` to one
        project, ``freelancer_id`` to invoices attributed to that
        freelancer; ``currency`` restricts to one invoice currency
        code (case-insensitive, surrounding space ignored — a blank
        currency is no restriction, the same discipline
        ``list_payments`` / ``list_payouts`` use); ``kind`` matches
        the stored kind exactly (``deposit`` / ``milestone`` /
        ``final``). Filters combine (AND). Each row also carries
        ``client_id`` alongside the joined names.
        """
        q = ("""SELECT i.*, p.title AS project_title,
                       c.id AS client_id, c.name AS client_name,
                       f.name AS freelancer_name
                FROM invoices i
                JOIN projects p ON p.id = i.project_id
                JOIN clients c ON c.id = p.client_id
                LEFT JOIN freelancers f ON f.id = i.freelancer_id""")
        clauses, args = [], []
        if status is not None:
            clauses.append("i.status = ?")
            args.append(status)
        if client_id is not None:
            clauses.append("c.id = ?")
            args.append(client_id)
        if project_id is not None:
            clauses.append("i.project_id = ?")
            args.append(project_id)
        if freelancer_id is not None:
            clauses.append("i.freelancer_id = ?")
            args.append(freelancer_id)
        code = (currency or "").strip().upper()
        if code:
            clauses.append("UPPER(i.currency) = ?")
            args.append(code)
        if kind is not None:
            clauses.append("i.kind = ?")
            args.append(kind)
        if assigned is not None:
            clauses.append("i.freelancer_id IS NOT NULL" if assigned
                           else "i.freelancer_id IS NULL")
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY i.id"
        return self.conn.execute(q, args).fetchall()

    def update_invoice(self, invoice_id: int, **fields) -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(
            f"UPDATE invoices SET {sets} WHERE id = ?",
            (*fields.values(), invoice_id),
        )
        self.conn.commit()

    def delete_invoice(self, invoice_id: int) -> bool:
        """Delete an invoice — ONLY a fresh draft with no payments.

        Exists to roll back `invoice create` when Stripe payment-link
        creation fails after the draft row was inserted (before 0.8.4
        each failure left an orphan draft behind). The guard makes the
        rollback safe to call unconditionally: anything that has left
        draft state or has money recorded against it is refused.
        Returns True when a row was deleted.
        """
        row = self.get_invoice(invoice_id)
        if row is None or row["status"] != "draft":
            return False
        paid = self.conn.execute(
            "SELECT COUNT(*) FROM payments WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchone()[0]
        if paid:
            return False
        self.conn.execute(
            "DELETE FROM invoices WHERE id = ?", (invoice_id,))
        self.conn.commit()
        return True

    def invoice_full(self, invoice_id: int) -> dict | None:
        """Invoice joined with project + client, as a plain dict.

        Includes the payment ledger summary: paid_cents, outstanding_cents,
        and the list of payments.
        """
        row = self.conn.execute(
            """SELECT i.*, p.title AS project_title, p.late_fee_pct,
                      p.late_fee_grace_days, p.contract_ack,
                      c.name AS client_name, c.email AS client_email,
                      c.phone AS client_phone,
                      c.dunning_day1, c.dunning_day7, c.dunning_day15,
                      f.name AS freelancer_name
               FROM invoices i
               JOIN projects p ON p.id = i.project_id
               JOIN clients c ON c.id = p.client_id
               LEFT JOIN freelancers f ON f.id = i.freelancer_id
               WHERE i.id = ?""",
            (invoice_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["paid_cents"] = self.paid_cents(invoice_id)
        d["outstanding_cents"] = d["amount_cents"] - d["paid_cents"]
        d["payments"] = self.payments(invoice_id)
        return d

    # -- webhook idempotency -------------------------------------------
    def webhook_event_seen(self, event_id: str) -> bool:
        """True if this Stripe event id was already processed.

        Lets the webhook handler drop retried deliveries (Stripe resends
        events until it gets a 2xx) so a replayed partial-payment event
        can never record the same payment twice.
        """
        return self.conn.execute(
            "SELECT 1 FROM webhook_events WHERE event_id = ?",
            (event_id,),
        ).fetchone() is not None

    def mark_webhook_event_processed(self, event_id: str, event_type: str,
                                     invoice_id: int | None = None) -> None:
        """Record that a Stripe event id was handled. Idempotent."""
        self.conn.execute(
            "INSERT OR IGNORE INTO webhook_events"
            "(event_id, event_type, invoice_id, received_at) "
            "VALUES (?, ?, ?, ?)",
            (event_id, event_type, invoice_id, now_iso()),
        )
        self.conn.commit()

    # -- payments ----------------------------------------------------
    def payments(self, invoice_id: int) -> list[dict]:
        """Payment ledger rows for an invoice, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM payments WHERE invoice_id = ? "
            "ORDER BY paid_at ASC, id ASC",
            (invoice_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_payments(self, invoice_id: int | None = None,
                      client_id: int | None = None,
                      freelancer_id: int | None = None,
                      currency: str | None = None,
                      method: str | None = None
                      ) -> list[dict]:
        """Payment ledger rows, newest first — the money-in mirror
        of `list_payouts()`.

        Each row joins its invoice (kind, status, currency,
        attribution), project, client, and attributed freelancer
        (name None when unassigned), so the whole ledger reads
        without cross-referencing `invoice show` per payment.
        Optional filters restrict to one invoice, one client, or
        one attributed freelancer; ``currency`` restricts to one
        invoice currency code (case-insensitive, surrounding space
        ignored); ``method`` restricts to payments recorded with
        exactly that method (case-insensitive, surrounding space
        ignored — ``bank`` does not match ``bank transfer``, and a
        payment with no method recorded never matches). A blank
        currency or method is no restriction. Filters combine (AND).
        """
        q = ("""SELECT pay.*, i.kind AS invoice_kind,
                       i.status AS invoice_status,
                       i.currency AS currency,
                       i.freelancer_id AS freelancer_id,
                       p.title AS project_title,
                       c.id AS client_id, c.name AS client_name,
                       f.name AS freelancer_name
                FROM payments pay
                JOIN invoices i ON i.id = pay.invoice_id
                JOIN projects p ON p.id = i.project_id
                JOIN clients c ON c.id = p.client_id
                LEFT JOIN freelancers f ON f.id = i.freelancer_id""")
        clauses: list[str] = []
        args: list = []
        if invoice_id is not None:
            clauses.append("pay.invoice_id = ?")
            args.append(invoice_id)
        if client_id is not None:
            clauses.append("c.id = ?")
            args.append(client_id)
        if freelancer_id is not None:
            clauses.append("i.freelancer_id = ?")
            args.append(freelancer_id)
        code = (currency or "").strip().upper()
        if code:
            clauses.append("UPPER(i.currency) = ?")
            args.append(code)
        how = (method or "").strip().lower()
        if how:
            clauses.append(
                "LOWER(TRIM(COALESCE(pay.method, ''))) = ?")
            args.append(how)
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY pay.paid_at DESC, pay.id DESC"
        return [dict(r) for r in self.conn.execute(q, args).fetchall()]

    def paid_cents(self, invoice_id: int) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM payments "
            "WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchone()
        return int(row[0])

    def outstanding_cents(self, invoice_id: int) -> int:
        inv = self.get_invoice(invoice_id)
        if not inv:
            raise ValueError(f"no invoice #{invoice_id}")
        return inv["amount_cents"] - self.paid_cents(invoice_id)

    def record_payment(self, invoice_id: int, amount_cents: int,
                       method: str = "manual", note: str | None = None,
                       paid_at: str | None = None) -> dict:
        """Record a payment (partial or full) against an invoice.

        Partial payments move the invoice to status 'partially-paid';
        a payment that clears the balance marks it 'paid' (paid_at set).
        Raises ValueError when the invoice does not exist, is void or
        already fully paid, or when the amount is not positive / exceeds
        the outstanding balance.
        """
        inv = self.get_invoice(invoice_id)
        if not inv:
            raise ValueError(f"no invoice #{invoice_id}")
        if inv["status"] == "void":
            raise ValueError(f"invoice #{invoice_id} is void")
        if inv["status"] == "paid":
            raise ValueError(f"invoice #{invoice_id} is already paid in full")
        if amount_cents <= 0:
            raise ValueError("payment amount must be positive")
        outstanding = inv["amount_cents"] - self.paid_cents(invoice_id)
        if amount_cents > outstanding:
            raise ValueError(
                f"payment of {amount_cents / 100:.2f} exceeds the outstanding "
                f"balance of {outstanding / 100:.2f}"
            )
        paid_at = paid_at or now_iso()
        self.conn.execute(
            "INSERT INTO payments(invoice_id, amount_cents, method, note, "
            "paid_at) VALUES (?, ?, ?, ?, ?)",
            (invoice_id, amount_cents, method, note, paid_at),
        )
        remaining = outstanding - amount_cents
        if remaining == 0:
            self.conn.execute(
                "UPDATE invoices SET status = 'paid', paid_at = ? "
                "WHERE id = ?",
                (paid_at, invoice_id),
            )
            status = "paid"
        else:
            self.conn.execute(
                "UPDATE invoices SET status = 'partially-paid' WHERE id = ?",
                (invoice_id,),
            )
            status = "partially-paid"
        self.conn.commit()
        return {
            "invoice_id": invoice_id,
            "paid_cents": amount_cents,
            "outstanding_cents": remaining,
            "status": status,
        }

    # -- payouts (agency mode: what the agency paid its freelancers) ---
    def record_payout(self, freelancer_id: int, amount_cents: int,
                      currency: str = "USD",
                      paid_at: str | None = None,
                      method: str | None = None,
                      note: str | None = None) -> dict:
        """Record a payout to a freelancer — money the agency sent them.

        This is a bookkeeping ledger only: nothing is transferred, and
        payouts are never derived from earnings automatically. A payout
        is refused when it would exceed what the agency has actually
        collected for that freelancer in that currency (collected from
        the payment ledger against their attributed, non-draft/void
        invoices, minus payouts already recorded) — you cannot pay out
        money you have not received yet.

        Raises ValueError when the freelancer does not exist, the amount
        is not positive, or the payout exceeds the collectable balance.
        """
        if not self.get_freelancer(freelancer_id):
            raise ValueError(f"no freelancer #{freelancer_id}")
        if amount_cents <= 0:
            raise ValueError("payout amount must be positive")
        currency = (currency or "USD").strip().upper() or "USD"
        if paid_at:
            try:
                datetime.fromisoformat(paid_at.replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(
                    f"invalid date {paid_at!r} — use YYYY-MM-DD or "
                    "an ISO-8601 datetime")
            paid_at = paid_at if "T" in paid_at else paid_at + "T00:00:00"
        paid_at = paid_at or now_iso()
        available = (self.freelancer_collected_cents(freelancer_id, currency)
                     - self.paid_out_cents(freelancer_id, currency))
        if amount_cents > available:
            raise ValueError(
                f"payout of {amount_cents / 100:.2f} {currency} exceeds "
                f"what is available for freelancer #{freelancer_id} "
                f"({available / 100:.2f} {currency} collected and unpaid)")
        cur = self.conn.execute(
            "INSERT INTO payouts(freelancer_id, amount_cents, currency, "
            "method, note, paid_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (freelancer_id, amount_cents, currency, method, note,
             paid_at, now_iso()),
        )
        self.conn.commit()
        return {"id": cur.lastrowid, "freelancer_id": freelancer_id,
                "amount_cents": amount_cents, "currency": currency,
                "paid_at": paid_at, "method": method, "note": note}

    def freelancer_collected_cents(self, freelancer_id: int,
                                   currency: str | None = None) -> int:
        """Collected cents for a freelancer's attributed invoices.

        The payment-ledger sum over the freelancer's invoices in a real
        state (drafts and voids excluded). Pass currency (case-insensitive)
        to restrict; None totals every currency — only meaningful when
        the caller knows there is just one.
        """
        q = ("""SELECT COALESCE(SUM(p.amount_cents), 0) FROM payments p
                JOIN invoices i ON i.id = p.invoice_id
                WHERE i.freelancer_id = ?
                  AND i.status NOT IN ('draft', 'void')""")
        args: list = [freelancer_id]
        if currency:
            q += " AND UPPER(i.currency) = ?"
            args.append(currency.strip().upper())
        row = self.conn.execute(q, args).fetchone()
        return int(row[0])

    def paid_out_cents(self, freelancer_id: int,
                       currency: str | None = None) -> int:
        """Payout-ledger total for a freelancer, optionally per currency."""
        q = ("SELECT COALESCE(SUM(amount_cents), 0) FROM payouts "
             "WHERE freelancer_id = ?")
        args: list = [freelancer_id]
        if currency:
            q += " AND currency = ?"
            args.append(currency.strip().upper())
        row = self.conn.execute(q, args).fetchone()
        return int(row[0])

    def list_payouts(self, freelancer_id: int | None = None,
                     currency: str | None = None,
                     method: str | None = None
                     ) -> list[dict]:
        """Payout ledger rows, newest first, optionally filtered.

        ``freelancer_id`` restricts to one freelancer; ``currency``
        restricts to one currency code (case-insensitive, surrounding
        space ignored); ``method`` restricts to payouts recorded with
        exactly that method (case-insensitive, surrounding space
        ignored — ``bank`` does not match ``bank transfer``, and a
        payout with no method recorded never matches). A blank
        currency or method is no restriction. Filters combine (AND).
        """
        q = ("SELECT p.*, f.name AS freelancer_name FROM payouts p "
             "JOIN freelancers f ON f.id = p.freelancer_id")
        clauses: list[str] = []
        args: list = []
        if freelancer_id is not None:
            clauses.append("p.freelancer_id = ?")
            args.append(freelancer_id)
        code = (currency or "").strip().upper()
        if code:
            clauses.append("UPPER(p.currency) = ?")
            args.append(code)
        how = (method or "").strip().lower()
        if how:
            clauses.append(
                "LOWER(TRIM(COALESCE(p.method, ''))) = ?")
            args.append(how)
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY p.paid_at DESC, p.id DESC"
        return [dict(r) for r in self.conn.execute(q, args).fetchall()]

    # -- dunning -----------------------------------------------------
    def record_dunning(self, invoice_id: int, stage: str) -> None:
        self.conn.execute(
            "INSERT INTO dunning_events(invoice_id, stage, sent_at) "
            "VALUES (?, ?, ?)",
            (invoice_id, stage, now_iso()),
        )
        self.conn.commit()

    def sent_stages(self, invoice_id: int) -> set[str]:
        rows = self.conn.execute(
            "SELECT stage FROM dunning_events WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchall()
        return {r["stage"] for r in rows}

    def dunning_events(self, invoice_id: int) -> list[dict]:
        """Dunning escalation ledger rows for one invoice, oldest first.

        The dated mirror of `sent_stages()` (which only answers which
        stages went out) — the read behind `invoice show`'s escalation
        lines, mirroring the dashboard's `web.db.dunning_events()`.
        """
        rows = self.conn.execute(
            "SELECT stage, sent_at FROM dunning_events "
            "WHERE invoice_id = ? ORDER BY sent_at ASC, id ASC",
            (invoice_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- message events (SMS / WhatsApp) ------------------------------
    def record_message(self, invoice_id: int, channel: str, stage: str,
                       to_addr: str, provider_sid: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO message_events(invoice_id, channel, stage, "
            "to_addr, provider_sid, sent_at) VALUES (?, ?, ?, ?, ?, ?)",
            (invoice_id, channel, stage, to_addr, provider_sid, now_iso()),
        )
        self.conn.commit()

    def message_sent(self, invoice_id: int, stage: str,
                     channel: str | None = None) -> bool:
        """True when a message event already exists for invoice+stage
        (optionally restricted to one channel). Messages, like dunning
        emails, are sent at most once per stage per invoice."""
        if channel:
            row = self.conn.execute(
                "SELECT 1 FROM message_events WHERE invoice_id = ? "
                "AND stage = ? AND channel = ? LIMIT 1",
                (invoice_id, stage, channel),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT 1 FROM message_events WHERE invoice_id = ? "
                "AND stage = ? LIMIT 1",
                (invoice_id, stage),
            ).fetchone()
        return row is not None

    def messages(self, invoice_id: int) -> list[dict]:
        """Message ledger rows for an invoice, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM message_events WHERE invoice_id = ? "
            "ORDER BY sent_at ASC, id ASC",
            (invoice_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def open_invoices(self) -> list[dict]:
        """Invoices still owed on (sent|overdue|partially-paid) with an
        outstanding balance > 0, oldest due date first (undated last).

        Same 'outstanding' definition as the dashboard totals: invoice
        amount minus the payment-ledger sum. Unlike overdue_invoices()
        this includes not-yet-due invoices — receivables already sent —
        which an aging report needs; drafts, paid, and void invoices
        are excluded.
        """
        rows = self.conn.execute(
            """SELECT i.*, p.title AS project_title, p.late_fee_pct,
                      p.late_fee_grace_days, c.name AS client_name,
                      c.email AS client_email, c.phone AS client_phone,
                      f.name AS freelancer_name,
                      COALESCE((SELECT SUM(p2.amount_cents) FROM payments p2
                                WHERE p2.invoice_id = i.id), 0) AS paid_cents
               FROM invoices i
               JOIN projects p ON p.id = i.project_id
               JOIN clients c ON c.id = p.client_id
               LEFT JOIN freelancers f ON f.id = i.freelancer_id
               WHERE i.status IN ('sent', 'overdue', 'partially-paid')
               ORDER BY (i.due_date IS NULL), i.due_date, i.id"""
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["outstanding_cents"] = d["amount_cents"] - d["paid_cents"]
            if d["outstanding_cents"] > 0:
                out.append(d)
        return out

    def all_payments(self) -> list[dict]:
        """Every payment-ledger row joined with invoice/project/client,
        oldest first — the reconciliation view behind the CSV export."""
        rows = self.conn.execute(
            """SELECT pay.*, i.kind AS invoice_kind, i.currency AS currency,
                      i.freelancer_id AS freelancer_id,
                      p.title AS project_title, c.name AS client_name
               FROM payments pay
               JOIN invoices i ON i.id = pay.invoice_id
               JOIN projects p ON p.id = i.project_id
               JOIN clients c ON c.id = p.client_id
               ORDER BY pay.paid_at ASC, pay.id ASC"""
        ).fetchall()
        return [dict(r) for r in rows]

    def overdue_invoices(self) -> list[dict]:
        """Invoices still unpaid (sent|overdue|partially-paid), past due_date,
        with an outstanding balance > 0."""
        rows = self.conn.execute(
            """SELECT i.*, p.title AS project_title, p.late_fee_pct,
                      p.late_fee_grace_days, c.name AS client_name,
                      c.email AS client_email, c.phone AS client_phone,
                      c.dunning_day1, c.dunning_day7, c.dunning_day15,
                      COALESCE((SELECT SUM(p2.amount_cents) FROM payments p2
                                WHERE p2.invoice_id = i.id), 0) AS paid_cents
               FROM invoices i
               JOIN projects p ON p.id = i.project_id
               JOIN clients c ON c.id = p.client_id
               WHERE i.status IN ('sent', 'overdue', 'partially-paid')
                 AND i.due_date IS NOT NULL
                 AND date(i.due_date) <= date('now')
               ORDER BY i.due_date"""
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["outstanding_cents"] = d["amount_cents"] - d["paid_cents"]
            if d["outstanding_cents"] > 0:
                out.append(d)
        return out

    def close(self) -> None:
        self.conn.close()
