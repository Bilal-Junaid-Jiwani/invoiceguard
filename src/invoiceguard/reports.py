"""Receivables aging report + CSV export (read-only).

Answers "who owes me what, and how late?" without opening the
dashboard, and gets the numbers out as CSV for an accountant. An
*open* invoice is one in status sent/overdue/partially-paid with an
outstanding balance > 0 — the same definition of outstanding the
dashboard totals use (invoice amount minus the payment-ledger sum).
Drafts, paid, and void invoices are not receivables and are excluded.

Aging buckets are by whole days overdue as of the report date; an
invoice due today (or later) is Current. Accrued late fees reuse the
contract §3 calculator in late_fees.py on the current outstanding
balance, so the report and `invoice late-fees` agree — with the same
honest caveat: no day-by-day amortization of payments made
mid-accrual. This module never writes to the database.
"""

from __future__ import annotations

import calendar
import csv
import io
from datetime import date, timedelta

from .db import DB, _validate_payout_schedule, pct_of_cents
from .late_fees import late_fee_summary

# (key, label) in display order.
BUCKETS = (
    ("current", "Current (not yet due)"),
    ("1-30", "1-30 days overdue"),
    ("31-60", "31-60 days overdue"),
    ("61-90", "61-90 days overdue"),
    ("90+", "90+ days overdue"),
)
BUCKET_LABELS = dict(BUCKETS)


def _as_date(value: str | date) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def aging_bucket(days_overdue: int | None) -> str:
    """Bucket key for a days-overdue count (None = no due date)."""
    if days_overdue is None or days_overdue <= 0:
        return "current"
    if days_overdue <= 30:
        return "1-30"
    if days_overdue <= 60:
        return "31-60"
    if days_overdue <= 90:
        return "61-90"
    return "90+"


def receivables_report(db: DB, as_of: str | date | None = None,
                       freelancer_id: int | None = None) -> dict:
    """Build the aging report over open invoices.

    Returns a dict with:
        as_of     — report date (ISO)
        rows      — one dict per open invoice (invoice fields plus
                    days_overdue, bucket, late_fees_cents,
                    total_due_cents), oldest debt first
        buckets   — {currency: [{key, label, count, outstanding_cents,
                    fees_cents, total_cents} for every bucket]}
        by_client — [{client_name, currency, count, outstanding_cents,
                    fees_cents, total_cents}] sorted by total due desc
        by_freelancer — like by_client but per attributed freelancer
                    (unattributed invoices are grouped under
                    "unassigned"), each entry also carrying the
                    freelancer's id (None for "unassigned") so callers
                    can join payout timing onto the row; entries are
                    grouped by name, like the client side, so two
                    roster freelancers sharing a name share one entry
                    and the id is the first one's.
        totals    — {currency: {count, outstanding_cents, fees_cents,
                    total_cents}}
    Aggregates are per currency — cents of different currencies are
    never added together.

    Pass freelancer_id to restrict the report to invoices attributed to
    one freelancer; rows for that filter still carry by_freelancer for
    the single filtered freelancer.
    """
    today = _as_date(as_of) if as_of else date.today()
    rows = []
    for inv in db.open_invoices():
        if (freelancer_id is not None
                and inv.get("freelancer_id") != freelancer_id):
            continue
        days = None
        if inv.get("due_date"):
            days = max(0, (today - _as_date(inv["due_date"])).days)
        late = late_fee_summary(inv, as_of=today)
        row = dict(inv)
        row["days_overdue"] = days
        row["bucket"] = aging_bucket(days)
        row["late_fees_cents"] = late["fees_cents"]
        row["total_due_cents"] = (inv["outstanding_cents"]
                                  + late["fees_cents"])
        rows.append(row)
    # Oldest debt first; undated invoices last.
    rows.sort(key=lambda r: (-(r["days_overdue"] or 0), r["id"]))

    def _blank() -> dict:
        return {"count": 0, "outstanding_cents": 0,
                "fees_cents": 0, "total_cents": 0}

    buckets: dict[str, list[dict]] = {}
    totals: dict[str, dict] = {}
    clients: dict[tuple[str, str], dict] = {}
    freelancers: dict[tuple[str, str], dict] = {}
    for row in rows:
        cur = row["currency"]
        if cur not in buckets:
            buckets[cur] = [dict({"key": k, "label": lbl}, **_blank())
                            for k, lbl in BUCKETS]
            totals[cur] = _blank()
        b = next(x for x in buckets[cur] if x["key"] == row["bucket"])
        f_name = row.get("freelancer_name") or "unassigned"
        f_agg = freelancers.setdefault(
            (f_name, cur), dict({"freelancer_name": f_name,
                                "freelancer_id": row.get("freelancer_id"),
                                "currency": cur}, **_blank()))
        for agg in (b, totals[cur], f_agg,
                    clients.setdefault((row["client_name"], cur),
                                       dict({"client_name": row["client_name"],
                                             "currency": cur}, **_blank()))):
            agg["count"] += 1
            agg["outstanding_cents"] += row["outstanding_cents"]
            agg["fees_cents"] += row["late_fees_cents"]
            agg["total_cents"] += row["total_due_cents"]
    by_client = sorted(clients.values(),
                       key=lambda c: (-c["total_cents"], c["client_name"]))
    by_freelancer = sorted(
        freelancers.values(),
        key=lambda c: (-c["total_cents"], c["freelancer_name"]))
    return {
        "as_of": today.isoformat(),
        "rows": rows,
        "buckets": buckets,
        "by_client": by_client,
        "by_freelancer": by_freelancer,
        "totals": totals,
    }


def _units(cents: int) -> str:
    """Cents as a plain decimal string for spreadsheets (1000.00)."""
    return f"{cents / 100:.2f}"


# Characters that make spreadsheet apps treat a cell as a formula or
# a command instead of text — see the OWASP "CSV Injection" cheat
# sheet. Client names, project titles, payment methods, and notes are
# free text, so a cell that *starts* with one of these gets a leading
# single quote. Spreadsheet apps render the cell as plain text (the
# quote is a text marker, not displayed), so nothing about a benign
# value changes — only the formula interpretation is defused.
_CSV_FORMULA_LEAD = ("=", "+", "-", "@", "|", "%", "\t", "\r")


def _csv_cell(value):
    """Neutralize CSV formula injection on one cell value."""
    if isinstance(value, str) and value[:1] in _CSV_FORMULA_LEAD:
        return "'" + value
    return value


INVOICE_CSV_COLUMNS = [
    "invoice_id", "client", "project", "kind", "status", "currency",
    "amount", "paid", "outstanding", "late_fees", "total_due",
    "due_date", "days_overdue", "freelancer",
    "payout_status", "payout_date", "bucket",
]


def invoices_csv(rows: list[dict], timing: dict | None = None) -> str:
    """One CSV row per open invoice (the receivables_report rows).

    Free-text cells (client, project, freelancer) are neutralized
    against CSV formula injection (see `_csv_cell`).

    Pass the same per-(freelancer, currency) agency-summary timing
    map the text report joins onto its \"by freelancer\" lines and
    each row also carries that freelancer's payout timing: the
    status (due / overdue / upcoming / settled / no schedule) in
    ``payout_status`` and the date it refers to in ``payout_date``
    — the missed run date when overdue, the next payout date when
    due or upcoming, empty for settled / no schedule. Unassigned
    invoices and freelancers with no timing entry carry empty cells
    rather than a misleading status. Without ``timing`` both columns
    stay empty, so a bare ``invoices_csv(rows)`` call is unchanged
    apart from the two new (empty) columns. The trailing ``bucket``
    column carries the row's aging bucket (``current`` / ``1-30`` /
    ``31-60`` / ``61-90`` / ``90+``), the same bucket the text
    report's aging section counts the invoice under.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(INVOICE_CSV_COLUMNS)
    for r in rows:
        status = ""
        payout_date = ""
        if timing is not None:
            t = timing.get((r.get("freelancer_id"), r["currency"]), {})
            status = t.get("payout_status") or ""
            if status == "overdue":
                payout_date = t.get("missed_payout_date") or ""
            elif status in ("due", "upcoming"):
                payout_date = t.get("next_payout_date") or ""
        w.writerow([_csv_cell(v) for v in [
            r["id"], r["client_name"], r["project_title"], r["kind"],
            r["status"], r["currency"],
            _units(r["amount_cents"]), _units(r["paid_cents"]),
            _units(r["outstanding_cents"]), _units(r["late_fees_cents"]),
            _units(r["total_due_cents"]),
            r["due_date"] or "",
            "" if r["days_overdue"] is None else r["days_overdue"],
            r.get("freelancer_name") or "",
            status, payout_date,
            r["bucket"],
        ]])
    return buf.getvalue()


INVOICE_REPORT_SUMMARY_CSV_COLUMNS = [
    "section", "currency", "label", "count",
    "outstanding", "fees", "total_due",
    "payout_status", "payout_date",
]


def invoice_report_summary_csv(report: dict,
                               timing: dict | None = None) -> str:
    """The `invoice report` aggregates as CSV — aging buckets, per-client
    and per-freelancer totals, the three sections the text report prints
    that `--csv` never carried.

    One row per aggregate, in the same order the text report prints
    them: per currency (sorted), every aging bucket in display order —
    including zero-count buckets — then the currency totals line
    (label ``total``); then the by-client rows in total-due-desc order,
    then the by-freelancer rows in the same order. Money is plain
    decimal strings (see `_units`); the count is the invoice count.

    Pass the same per-(freelancer, currency) agency-summary timing
    map the text report joins onto its "by freelancer" lines and each
    by-freelancer row also carries that freelancer's payout timing:
    the status (due / overdue / upcoming / settled / no schedule) in
    ``payout_status`` and the date it refers to in ``payout_date`` —
    the missed run date when overdue, the next payout date when due
    or upcoming, empty for settled / no schedule (see
    `_payout_date_for`). The "unassigned" group and freelancers with
    no timing entry carry empty cells rather than a misleading status;
    aging and by-client rows carry empty timing cells (the timing
    belongs to a freelancer, not to a bucket or a client). Without
    ``timing`` the by-freelancer timing cells stay empty. Free-text
    labels (client / freelancer names) are neutralized against CSV
    formula injection (see `_csv_cell`). An empty book exports a
    header-only CSV. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(INVOICE_REPORT_SUMMARY_CSV_COLUMNS)
    for cur in sorted(report["buckets"]):
        for b in report["buckets"][cur]:
            w.writerow([_csv_cell(v) for v in [
                "aging", cur, b["label"], b["count"],
                _units(b["outstanding_cents"]), _units(b["fees_cents"]),
                _units(b["total_cents"]), "", "",
            ]])
        t = report["totals"][cur]
        w.writerow([_csv_cell(v) for v in [
            "aging", cur, "total", t["count"],
            _units(t["outstanding_cents"]), _units(t["fees_cents"]),
            _units(t["total_cents"]), "", "",
        ]])
    for c in report["by_client"]:
        w.writerow([_csv_cell(v) for v in [
            "by_client", c["currency"], c["client_name"], c["count"],
            _units(c["outstanding_cents"]), _units(c["fees_cents"]),
            _units(c["total_cents"]), "", "",
        ]])
    for f in report["by_freelancer"]:
        status = ""
        payout_date = ""
        if timing is not None:
            t = timing.get((f.get("freelancer_id"), f["currency"]), {})
            status = t.get("payout_status") or ""
            payout_date = _payout_date_for(status, t)
        w.writerow([_csv_cell(v) for v in [
            "by_freelancer", f["currency"], f["freelancer_name"],
            f["count"],
            _units(f["outstanding_cents"]), _units(f["fees_cents"]),
            _units(f["total_cents"]), status, payout_date,
        ]])
    return buf.getvalue()


INVOICE_LIST_CSV_COLUMNS = [
    "invoice_id", "kind", "status", "amount", "currency", "project",
    "freelancer", "due_date", "payout_status", "payout_date",
]


def invoice_list_csv(rows: list[dict],
                     timing: dict | None = None) -> str:
    """The invoice list as CSV — one row per `list_invoices()` row,
    in the same id order the text list prints them.

    *rows* are `list_invoices()` rows (sqlite rows or dicts). The
    columns mirror what the text lines print: the invoice id, kind,
    status, amount, currency, project title, the attributed
    freelancer's name (empty when unassigned, exactly like the text
    lines omitting the bracketed name), and the due date (empty when
    unset, exactly like the text lines printing `-`). The amount is
    the stored cents as a plain decimal string (see `_units`), like
    the other CSV exports; the text view renders it as money.

    Pass the same per-(freelancer, currency) agency-summary timing
    map the text list joins onto its lines and each row also carries
    that freelancer's payout timing: the status (due / overdue /
    upcoming / settled / no schedule) in ``payout_status`` and the
    date it refers to in ``payout_date`` — the missed run date when
    overdue, the next payout date when due or upcoming, empty for
    settled / no schedule. Unassigned invoices and freelancers with
    no timing entry carry empty cells rather than a misleading
    status. Without ``timing`` both columns stay empty, so a bare
    ``invoice_list_csv(rows)`` call is unchanged apart from the two
    new (empty) columns.

    Free-text cells (project title, freelancer name) are neutralized
    against CSV formula injection (see `_csv_cell`). An empty list
    exports a header-only CSV. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(INVOICE_LIST_CSV_COLUMNS)
    for r in rows:
        status = ""
        payout_date = ""
        if timing is not None:
            t = timing.get((r["freelancer_id"], r["currency"]), {})
            status = t.get("payout_status") or ""
            if status == "overdue":
                payout_date = t.get("missed_payout_date") or ""
            elif status in ("due", "upcoming"):
                payout_date = t.get("next_payout_date") or ""
        w.writerow([_csv_cell(v) for v in [
            r["id"], r["kind"], r["status"],
            _units(r["amount_cents"]), r["currency"],
            r["project_title"], r["freelancer_name"] or "",
            r["due_date"] or "",
            status, payout_date,
        ]])
    return buf.getvalue()


LATE_FEES_CSV_COLUMNS = [
    "invoice_id", "client", "project", "currency",
    "due_date", "late_fee_pct", "grace_days", "accrual_start",
    "as_of", "outstanding", "months_billed", "fees", "total_due",
]

# The escalation-stage codes the dashboard index prints, mapped to
# the display labels the page renders (web.db.STAGE_DISPLAY) — the
# CSV carries what the page shows, not the code.
_DASHBOARD_STAGE_DISPLAY = {
    "day1": "Day 1", "day7": "Day 7", "day15": "Day 15",
}
# Reminder stages: the escalation stages plus the manual one-off
# reminder `invoice notify` records (web.db.MESSAGE_STAGE_DISPLAY).
_MESSAGE_STAGE_DISPLAY = {**_DASHBOARD_STAGE_DISPLAY, "manual": "Manual"}

DASHBOARD_INVOICES_CSV_COLUMNS = [
    "invoice_id", "client", "project", "kind", "status", "amount",
    "currency", "paid", "outstanding", "freelancer", "due_date",
    "days_overdue", "escalation_stage", "payout_status", "payout_date",
]


def dashboard_invoices_csv(rows: list[dict],
                           timing: dict | None = None) -> str:
    """The dashboard index as CSV — one row per `list_invoices()` row.

    *rows* are the web dashboard's `list_invoices()` rows (dicts with
    the client/project/freelancer names, the paid and outstanding
    cents, the escalation stage code, and the days-overdue count).
    The columns mirror what the index page prints: the invoice id,
    client, project, kind, status, amount, currency, paid and
    outstanding (the page's paid-sub line), the attributed
    freelancer's name (empty when unassigned, exactly like the page
    omitting the name), the due date (empty when unset, exactly like
    the page printing `—`), the days overdue (0 when the invoice is
    not overdue — the page omits the tag for 0), and the
    escalation stage label (`Day 1` / `Day 7` / `Day 15`, empty when
    no dunning stage has fired yet). The money columns are the stored
    cents as plain decimal strings (see `_units`), like the other CSV
    exports; the page renders them as money. Rows keep the page's
    newest-first order.

    Pass the same per-(freelancer, currency) agency-summary timing
    map the `invoice list` CSV joins onto its rows and each row also
    carries that freelancer's payout timing: the status (due /
    overdue / upcoming / settled / no schedule) in ``payout_status``
    and the date it refers to in ``payout_date`` — the missed run
    date when overdue, the next payout date when due or upcoming,
    empty for settled / no schedule. Unassigned invoices and
    freelancers with no timing entry carry empty cells rather than a
    misleading status. Without ``timing`` both columns stay empty, so
    a bare ``dashboard_invoices_csv(rows)`` call is unchanged apart
    from the two new (empty) columns.

    Free-text cells (client, project, freelancer) are neutralized
    against CSV formula injection (see `_csv_cell`). An empty list
    exports a header-only CSV. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(DASHBOARD_INVOICES_CSV_COLUMNS)
    for r in rows:
        status = ""
        payout_date = ""
        if timing is not None:
            t = timing.get((r.get("freelancer_id"), r["currency"]), {})
            status = t.get("payout_status") or ""
            if status == "overdue":
                payout_date = t.get("missed_payout_date") or ""
            elif status in ("due", "upcoming"):
                payout_date = t.get("next_payout_date") or ""
        w.writerow([_csv_cell(v) for v in [
            r["id"], r["client_name"], r["project_title"], r["kind"],
            r["status"],
            _units(r["amount_cents"]), r["currency"],
            _units(r["paid_cents"]), _units(r["outstanding_cents"]),
            r.get("freelancer_name") or "",
            (r["due_date"] or "")[:10],
            "" if r["days_overdue"] is None else r["days_overdue"],
            _DASHBOARD_STAGE_DISPLAY.get(r.get("stage") or "", ""),
            status, payout_date,
        ]])
    return buf.getvalue()


DASHBOARD_PAYOUTS_CSV_COLUMNS = [
    "freelancer", "payout_status", "payout_currencies", "payout_date",
]


def dashboard_payouts_csv(rows: list[dict]) -> str:
    """The dashboard index's Payouts section as CSV — one row per
    per-freelancer payout-timing row, in the same roster order the
    page prints them.

    *rows* are the web dashboard's `_dashboard_payouts()` rows (dicts
    with the freelancer's name, the rollup payout status, the
    currency count sharing that status, and the missed / next payout
    dates). The columns mirror what the Payouts section prints: the
    freelancer's name and the timing — but the page's phrase
    ("payout due (2 currencies, next payout 2026-12-09)") is split
    into machine-usable columns, like the other CSV exports: the
    status (due / overdue / upcoming / settled / no schedule) in
    ``payout_status``, the number of currencies sharing that status
    in ``payout_currencies``, and the date it refers to in
    ``payout_date`` — the missed run date when overdue, the next
    payout date when due or upcoming, empty for settled / no
    schedule (see `_payout_date_for`). A freelancer whose currencies
    disagree (some settled, some unscheduled) has no row on the page
    and none here either, rather than a misleading status — the page
    omits the row and the export follows it. An empty roster exports
    a header-only CSV.

    Free-text cells (freelancer names) are neutralized against CSV
    formula injection (see `_csv_cell`). Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(DASHBOARD_PAYOUTS_CSV_COLUMNS)
    for r in rows:
        status = r.get("status") or ""
        w.writerow([_csv_cell(v) for v in [
            r.get("name") or "",
            status,
            ("" if r.get("payout_currencies") is None
             else r["payout_currencies"]),
            _payout_date_for(status, r),
        ]])
    return buf.getvalue()


INVOICE_DETAIL_CSV_COLUMNS = [
    "invoice_id", "client", "client_email", "project", "kind", "status",
    "paid_late", "amount", "currency", "paid", "outstanding",
    "freelancer", "due_date", "days_overdue", "escalation_stage",
    "sent_date", "paid_in_full_date", "contract_ack", "ack_date",
    "deposit_pct", "late_fee_rate_pct", "late_fee_grace_days",
    "accrued_fees", "accrual_months", "accrual_start", "total_with_fees",
    "project_value", "project_currency",
    "payout_status", "payout_date",
]


def invoice_detail_csv(invoice: dict, late: dict | None = None,
                       timing: dict | None = None) -> str:
    """The dashboard invoice detail page as CSV — one row for the invoice.

    *invoice* is the web dashboard's `get_invoice()` dict and *late*
    the `late_fee_summary()` dict for it (the same two dicts the
    detail page prints). The columns mirror what the page prints: the
    invoice id, client and client email, project, kind, status, the
    paid-late flag (`late` when the invoice was paid after its due
    date, empty otherwise — exactly like the chip's `· late`), amount,
    currency, paid and outstanding, the attributed freelancer's name
    (empty when unassigned, exactly like the page omitting the row),
    the due date (empty when unset, exactly like the page printing
    `—`), the days overdue (empty when the invoice is not overdue —
    the page omits the tag for 0), and the escalation stage label
    (`Day 1` / `Day 7` / `Day 15`, empty when no dunning stage has
    fired yet); then the detail-only facts the index CSV does not
    carry — the sent date, the paid-in-full date, the contract
    acknowledgment (`ack` / `no-ack`, the same convention the project
    list CSV uses) with its date, the deposit percent, the late-fee
    rate and grace days, the accrued fees with the months billed and
    the accrual start, the total with fees, and the project value
    with its currency. The money columns are the stored cents as
    plain decimal strings (see `_units`), like the other CSV exports;
    the page renders them as money. Dates are the first ten
    characters of the stored timestamps, exactly like the page.

    Pass the same per-(freelancer, currency) agency-summary timing
    map the `invoice list` CSV joins onto its rows and the row also
    carries that freelancer's payout timing: the status (due /
    overdue / upcoming / settled / no schedule) in ``payout_status``
    and the date it refers to in ``payout_date`` — the missed run
    date when overdue, the next payout date when due or upcoming,
    empty for settled / no schedule. Unassigned invoices and
    freelancers with no timing entry carry empty cells rather than a
    misleading status. Without ``timing`` both columns stay empty, so
    a bare ``invoice_detail_csv(invoice, late)`` call is unchanged
    apart from the two new (empty) columns. Without ``late`` the fee
    cells are zero/empty and the total with fees is the outstanding
    balance, so a bare call needs no accrual lookup.

    Free-text cells (client, client email, project title, freelancer
    name) are neutralized against CSV formula injection (see
    `_csv_cell`). Read-only.
    """
    status = ""
    payout_date = ""
    if timing is not None:
        t = timing.get((invoice.get("freelancer_id"),
                        invoice["currency"]), {})
        status = t.get("payout_status") or ""
        if status == "overdue":
            payout_date = t.get("missed_payout_date") or ""
        elif status in ("due", "upcoming"):
            payout_date = t.get("next_payout_date") or ""
    if late is not None:
        rate = late.get("rate_pct", invoice.get("late_fee_pct"))
        fees_cents = late.get("fees_cents", 0)
        months = late.get("months", 0)
        accrual_start = late.get("accrual_start") or ""
        total_cents = late.get("total_cents")
    else:
        rate = invoice.get("late_fee_pct")
        fees_cents = 0
        months = 0
        accrual_start = ""
        total_cents = None
    if total_cents is None:
        total_cents = invoice.get("outstanding_cents", 0)
    project_value = invoice.get("project_amount_cents")
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(INVOICE_DETAIL_CSV_COLUMNS)
    w.writerow([_csv_cell(v) for v in [
        invoice.get("id"), invoice.get("client_name"),
        invoice.get("client_email") or "", invoice.get("project_title"),
        invoice.get("kind"), invoice.get("status"),
        "late" if invoice.get("paid_late") else "",
        _units(invoice.get("amount_cents", 0)), invoice.get("currency"),
        _units(invoice.get("paid_cents", 0)),
        _units(invoice.get("outstanding_cents", 0)),
        invoice.get("freelancer_name") or "",
        (invoice.get("due_date") or "")[:10],
        "" if invoice.get("days_overdue") is None
        else invoice.get("days_overdue"),
        _DASHBOARD_STAGE_DISPLAY.get(invoice.get("stage") or "", ""),
        (invoice.get("sent_at") or "")[:10],
        (invoice.get("paid_at") or "")[:10],
        "ack" if invoice.get("contract_ack") else "no-ack",
        (invoice.get("contract_ack_at") or "")[:10],
        "" if invoice.get("deposit_pct") is None
        else str(invoice.get("deposit_pct")),
        "" if rate is None else str(rate),
        "" if invoice.get("late_fee_grace_days") is None
        else str(int(invoice.get("late_fee_grace_days"))),
        _units(fees_cents), months, accrual_start,
        _units(total_cents),
        "" if project_value is None else _units(project_value),
        invoice.get("project_currency") or "",
        status, payout_date,
    ]])
    return buf.getvalue()


INVOICE_TIMELINE_CSV_COLUMNS = [
    "invoice_id", "date", "event", "amount", "currency", "method",
    "stage",
]

_TIMELINE_EVENT_NAMES = {
    "contract_ack": "Contract acknowledged",
    "sent": "Invoice sent",
    "payment": "Payment received",
    "dunning": "Escalation",
    "message": "Reminder",
    "paid": "Paid",
}


def invoice_timeline_csv(invoice: dict, timeline: list[dict]) -> str:
    """The dashboard invoice detail page's timeline as CSV — one row
    per timeline event, in the same chronological order the page
    prints them.

    *invoice* is the web dashboard's `get_invoice()` dict and
    *timeline* the `web.db.build_timeline()` list for it (the same
    two inputs the detail page prints). The columns mirror what the
    page prints: the invoice id (on every row, so the file stands
    alone), the date (the first ten characters of the stored
    timestamp, exactly like the page), and the event — the page's
    label with the money, method, and stage split out into their own
    columns, so the money stays machine-usable: the payment amount
    as a plain decimal string (see `_units`) in ``amount`` with the
    invoice's currency in ``currency``, the payment ``method`` (empty
    when the payment was manual, exactly like the page omitting
    ``(manual)``), and the escalation ``stage`` label (`Day 1` /
    `Day 7` / `Day 15`) on dunning rows. Reminder rows carry the
    channel (`sms` / `whatsapp`) in ``method`` and the reminder
    ``stage`` label (`Day 1` / `Day 7` / `Day 15` / `Manual`) in
    ``stage``. Other rows carry empty amount / currency / method /
    stage cells rather than a misleading value. An invoice with no
    events yet (still a draft) exports a header-only CSV.

    Free-text cells (the payment method and the reminder channel)
    are neutralized against CSV formula injection (see `_csv_cell`).
    Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(INVOICE_TIMELINE_CSV_COLUMNS)
    for t in timeline:
        kind = t.get("kind") or ""
        amount = ""
        currency = ""
        method = ""
        stage = ""
        if kind == "payment":
            amount = _units(t.get("amount_cents", 0))
            currency = invoice.get("currency") or ""
            method = t.get("method") or ""
            if method == "manual":
                method = ""
        elif kind == "dunning":
            stage = (t.get("stage_label")
                     or _DASHBOARD_STAGE_DISPLAY.get(t.get("stage") or "",
                                                      t.get("stage") or ""))
        elif kind == "message":
            method = t.get("channel") or ""
            stage = (t.get("stage_label")
                     or _MESSAGE_STAGE_DISPLAY.get(t.get("stage") or "",
                                                   t.get("stage") or ""))
        event = _TIMELINE_EVENT_NAMES.get(kind) or t.get("label") or ""
        w.writerow([_csv_cell(v) for v in [
            invoice.get("id"), (t.get("at") or "")[:10], event,
            amount, currency, method, stage,
        ]])
    return buf.getvalue()


INVOICE_PAYMENTS_CSV_COLUMNS = [
    "invoice_id", "date", "amount", "currency", "method", "note",
]


def invoice_payments_csv(invoice: dict, payments: list[dict]) -> str:
    """The dashboard invoice detail page's payments ledger as CSV —
    one row per recorded payment, in the same oldest-first order the
    page prints them.

    *invoice* is the web dashboard's `get_invoice()` dict and
    *payments* the `web.db.payments()` list for it (the same two
    inputs the detail page prints). The columns mirror what the
    ledger prints: the invoice id (on every row, so the file stands
    alone), the date (the first ten characters of the stored
    timestamp, exactly like the page), the payment amount as a plain
    decimal string (see `_units`) with the invoice's currency, the
    payment method, and the note — empty when unset, exactly like
    the other CSV exports (the page prints an em dash there).
    An invoice with no payments recorded yet exports a header-only
    CSV.

    Free-text cells (the payment method and note) are neutralized
    against CSV formula injection (see `_csv_cell`). Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(INVOICE_PAYMENTS_CSV_COLUMNS)
    for p in payments:
        w.writerow([_csv_cell(v) for v in [
            invoice.get("id"), (p.get("paid_at") or "")[:10],
            _units(p.get("amount_cents", 0)),
            invoice.get("currency") or "",
            p.get("method") or "", p.get("note") or "",
        ]])
    return buf.getvalue()


def late_fees_csv(invoice: dict, summary: dict,
                  as_of: str | date | None = None) -> str:
    """The late-fee accrual view as CSV — one row for the invoice.

    *invoice* is a `db.invoice_full()` dict and *summary* the
    `late_fee_summary()` dict for it (the same two dicts the text
    view prints). The columns mirror what the text lines print: the
    invoice id, client, project, currency, due date, monthly rate,
    grace days, accrual start, the as-of date the accrual was
    computed for, the outstanding balance, months billed, accrued
    fees, and total due. Money is the stored cents as plain decimal
    strings (see `_units`), like the other CSV exports; the text view
    renders it as money. The outstanding cell is derived from the
    summary (`total_cents - fees_cents`), so a bare call needs no
    ledger lookup — it is the same outstanding balance the text view
    prints. An invoice with no due date carries empty due-date and
    accrual-start cells and zero months/fees, exactly like the text
    view's \"no due date: no fees accrue\" line; an invoice whose
    accrual has started but no full month has elapsed yet still
    carries its accrual start, exactly like the text view.

    Free-text cells (client name, project title) are neutralized
    against CSV formula injection (see `_csv_cell`). Read-only.
    """
    effective_as_of = _as_date(as_of).isoformat() if as_of else date.today().isoformat()
    rate = summary.get("rate_pct", invoice.get("late_fee_pct"))
    grace = invoice.get("late_fee_grace_days")
    outstanding_cents = (summary.get("total_cents", 0)
                         - summary.get("fees_cents", 0))
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(LATE_FEES_CSV_COLUMNS)
    w.writerow([_csv_cell(v) for v in [
        invoice.get("id"), invoice.get("client_name"),
        invoice.get("project_title"), invoice.get("currency"),
        invoice.get("due_date") or "",
        "" if rate is None else str(rate),
        "" if grace is None else str(int(grace)),
        summary.get("accrual_start") or "",
        effective_as_of,
        _units(outstanding_cents),
        summary.get("months", 0),
        _units(summary.get("fees_cents", 0)),
        _units(summary.get("total_cents", 0)),
    ]])
    return buf.getvalue()


PROJECT_SIGN_STATUS_CSV_COLUMNS = [
    "project_id", "project", "client", "status",
    "signer", "signed_at", "contract_sha256",
    "acknowledged", "ack_at", "signing_link",
]


def project_sign_status_csv(project, signature=None,
                            client_name=None) -> str:
    """The contract sign-status view as CSV — one row for the project.

    *project* is a `db.get_project()` row and *signature* the
    `db.get_signature_for_project()` dict for it (or None when no
    signature was ever requested) — the same two records the text
    view prints. *client_name* is the owning client's name, so the
    row stands alone; it is empty when not supplied. The columns
    mirror what the text lines print: the project id, title, and
    client, the status — `signed`, `awaiting signature`,
    `acknowledged` (deposit-link acknowledgment with no signature
    requested yet), or `no signature request` — the signer, signed
    date, and contract SHA-256 when signed (empty otherwise, exactly
    like the text view omitting them), the acknowledgment — `yes` /
    `no`, exactly like the text view's `contract acknowledged` line —
    with its date when set, and the signing link while a signature
    is still outstanding (empty otherwise, exactly like the text
    view printing the link only then). A signed contract is an
    acknowledgment, so a signed row always carries `yes` with the
    ack date, exactly like the text view.

    Free-text cells (project title, client name, signer name) are
    neutralized against CSV formula injection (see `_csv_cell`).
    Read-only.
    """
    acked = bool(project.get("contract_ack"))
    if signature and signature.get("status") == "signed":
        status = "signed"
        signer = signature.get("signer_name") or ""
        signed_at = signature.get("signed_at") or ""
        contract_hash = signature.get("contract_hash") or ""
        signing_link = ""
    elif signature:
        status = "awaiting signature"
        signer = ""
        signed_at = ""
        contract_hash = ""
        signing_link = (f"http://127.0.0.1:8000/sign/{signature['token']}"
                        if signature.get("token") else "")
    elif acked:
        status = "acknowledged"
        signer = ""
        signed_at = ""
        contract_hash = ""
        signing_link = ""
    else:
        status = "no signature request"
        signer = ""
        signed_at = ""
        contract_hash = ""
        signing_link = ""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(PROJECT_SIGN_STATUS_CSV_COLUMNS)
    w.writerow([_csv_cell(v) for v in [
        project.get("id"), project.get("title"),
        client_name or "",
        status, signer, signed_at, contract_hash,
        "yes" if acked else "no",
        project.get("contract_ack_at") or "",
        signing_link,
    ]])
    return buf.getvalue()


CLIENT_LIST_CSV_COLUMNS = [
    "client_id", "client", "email", "phone",
    "dunning_day1", "dunning_day7", "dunning_day15",
]


def _dunning_override_cell(value) -> str:
    """One dunning-override cell, exactly as the text list prints it.

    The stored override is NULL when the client uses the global
    default (empty cell — the text list omits the stage entirely),
    0 when the stage is disabled for this client (``off``, like the
    text list's ``day7=off``), and a positive int for a custom
    threshold.
    """
    if value is None:
        return ""
    if int(value) <= 0:
        return "off"
    return str(int(value))


def client_list_csv(rows: list[dict]) -> str:
    """The client list as CSV — one row per `list_clients()` row,
    in the same id order the text list prints them.

    *rows* are `list_clients()` rows (sqlite rows or dicts). The
    columns mirror what the text lines print: the client id, name,
    email, and phone (empty when unset, exactly like the text lines
    printing nothing), plus the per-client dunning-policy overrides
    the text lines carry in the ``[dunning ...]`` marker — one cell
    per stage (see `_dunning_override_cell`): the custom threshold,
    ``off`` when the stage is disabled for this client, empty when
    the client uses the global default. The client list carries no
    `--as-of`, so — like the invoice list CSV — there are no payout
    timing columns here.

    Free-text cells (client name, email, phone) are neutralized
    against CSV formula injection (see `_csv_cell`). An empty list
    exports a header-only CSV. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CLIENT_LIST_CSV_COLUMNS)
    for r in rows:
        w.writerow([_csv_cell(v) for v in [
            r["id"], r["name"], r["email"] or "", r["phone"] or "",
            _dunning_override_cell(r["dunning_day1"]),
            _dunning_override_cell(r["dunning_day7"]),
            _dunning_override_cell(r["dunning_day15"]),
        ]])
    return buf.getvalue()


PROJECT_LIST_CSV_COLUMNS = [
    "project_id", "project", "client", "amount", "currency",
    "contract_ack",
]


def project_list_csv(rows: list[dict]) -> str:
    """The project list as CSV — one row per `list_projects()` row,
    in the same id order the text list prints them.

    *rows* are `list_projects()` rows (sqlite rows or dicts). The
    columns mirror what the text lines print: the project id, title,
    client name, amount, currency, and the contract-acknowledgment
    state (``ack`` / ``no-ack``, exactly like the bracket the text
    lines print). The amount is the stored cents as a plain decimal
    string (see `_units`), like the other CSV exports; the text view
    renders it as money. The project list carries no `--as-of`, so —
    like the invoice list CSV — there are no payout timing columns
    here.

    Free-text cells (project title, client name) are neutralized
    against CSV formula injection (see `_csv_cell`). An empty list
    exports a header-only CSV. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(PROJECT_LIST_CSV_COLUMNS)
    for r in rows:
        w.writerow([_csv_cell(v) for v in [
            r["id"], r["title"], r["client_name"],
            _units(r["amount_cents"]), r["currency"],
            "ack" if r["contract_ack"] else "no-ack",
        ]])
    return buf.getvalue()


FREELANCER_LIST_CSV_COLUMNS = [
    "freelancer_id", "freelancer", "email", "phone", "split_pct",
    "payout_status", "payout_date",
]


def freelancer_list_csv(rows: list,
                        timing: dict | None = None) -> str:
    """The freelancer roster as CSV — one row per `list_freelancers`
    row, in the same order the text list prints them.

    *rows* are `list_freelancers()` rows (sqlite rows or dicts). The
    columns mirror what the text list prints: the freelancer, their
    contact details, and the revenue-split percentage when one is set
    (empty when no split is set, exactly like the text list omitting
    the split) — the split is the stored value, not a formatted
    percent, matching the other CSV exports.

    Pass the same per-freelancer timing map the text list joins onto
    its lines (`payout_schedule_timing()`) and each row also carries
    that timing: the status (due / overdue / upcoming / settled /
    no schedule) in ``payout_status`` and the date it refers to in
    ``payout_date`` — the missed run date when overdue, the next
    payout date when due or upcoming, empty for settled / no schedule.
    A freelancer whose currencies disagree (some settled, some
    unscheduled) carries no status in the map, so both cells stay
    empty rather than carrying a misleading one; freelancers with no
    billable invoices have no timing entry at all and also carry empty
    cells. Without ``timing`` both columns stay empty, so a bare
    ``freelancer_list_csv(rows)`` call is unchanged apart from the two
    new (empty) columns.

    Free-text cells (freelancer name, email, phone) are neutralized
    against CSV formula injection (see `_csv_cell`). An empty roster
    exports a header-only CSV. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(FREELANCER_LIST_CSV_COLUMNS)
    for r in rows:
        status = ""
        payout_date = ""
        if timing is not None:
            t = timing.get(r["id"], {})
            status = t.get("payout_status") or ""
            if status == "overdue":
                payout_date = t.get("missed_payout_date") or ""
            elif status in ("due", "upcoming"):
                payout_date = t.get("next_payout_date") or ""
        w.writerow([_csv_cell(v) for v in [
            r["id"], r["name"], r["email"] or "", r["phone"] or "",
            "" if r["split_pct"] is None else r["split_pct"],
            status, payout_date,
        ]])
    return buf.getvalue()


FREELANCER_SHOW_CSV_COLUMNS = [
    "freelancer_id", "freelancer", "email", "phone", "split_pct",
    "schedule_cadence", "schedule_day", "currency",
    "billed", "collected", "outstanding", "invoice_count",
    "paid_out", "still_owed",
    "expected_share", "still_due_to_freelancer",
    "payout_status", "payout_date",
]


def freelancer_show_csv(freelancer, rows: list[dict],
                         timing: dict | None = None) -> str:
    """One freelancer's detail view as CSV — one row per
    `freelancer_earnings()` row, in the same order the text view
    prints them.

    *freelancer* is the `get_freelancer()` row (sqlite row or dict)
    and *rows* are that freelancer's `freelancer_earnings()` rows.
    The columns mirror what the text view prints: the freelancer's
    contact details and revenue-split percentage when one is set
    (empty when no split is set, exactly like the text view omitting
    the split), the payout schedule's cadence and day (both empty
    when no schedule is set), and per currency the same money the
    earnings lines print — billed, collected, outstanding, invoice
    count, paid out, still owed — plus the split-derived expected
    share of what was collected and what is still due to the
    freelancer after payouts. Those two share cells are empty on
    no-split rows and on the no-billable row, exactly like the text
    view printing no share there, rather than an invented 0.

    Pass the same per-currency timing map the text view joins onto
    its earnings lines (the `agency_summary()` rows keyed by
    currency) and each row also carries that timing: the status (due
    / overdue / upcoming / settled / no schedule) in
    ``payout_status`` and the date it refers to in ``payout_date``
    — the missed run date when overdue, the next payout date when
    due or upcoming, empty for settled / no schedule. The
    no-billable row has no currency and no timing entry, so both
    cells stay empty rather than carrying a misleading status.
    Without ``timing`` both columns stay empty, so a bare
    ``freelancer_show_csv(f, rows)`` call is unchanged apart from
    the two new (empty) columns.

    Free-text cells (freelancer name, email, phone) are neutralized
    against CSV formula injection (see `_csv_cell`). The attributed
    invoice lines and the recorded payouts have their own exports
    (`freelancer_show_invoices_csv`,
    `freelancer_show_payouts_csv`). Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(FREELANCER_SHOW_CSV_COLUMNS)
    for r in rows:
        currency = r["currency"] or ""
        status = ""
        payout_date = ""
        if timing is not None and currency:
            t = timing.get(currency, {})
            status = t.get("payout_status") or ""
            payout_date = _payout_date_for(status, t)
        has_share = bool(currency) and \
            r["expected_payout_cents"] is not None
        w.writerow([_csv_cell(v) for v in [
            freelancer["id"], freelancer["name"],
            freelancer["email"] or "", freelancer["phone"] or "",
            "" if freelancer["split_pct"] is None
            else freelancer["split_pct"],
            freelancer["payout_cadence"] or "",
            "" if freelancer["payout_day"] is None
            else freelancer["payout_day"],
            currency,
            _units(r["invoiced_cents"]), _units(r["collected_cents"]),
            _units(r["outstanding_cents"]), r["invoice_count"],
            _units(r["paid_out_cents"]), _units(r["still_owed_cents"]),
            (_units(r["expected_payout_cents"]) if has_share else ""),
            (_units(r["still_due_to_freelancer_cents"])
             if has_share else ""),
            status, payout_date,
        ]])
    return buf.getvalue()


FREELANCER_SHOW_INVOICES_CSV_COLUMNS = [
    "freelancer_id", "freelancer", "invoice_id", "client", "currency",
    "amount", "collected", "outstanding", "status",
    "payout_status", "payout_date",
]


def freelancer_show_invoices_csv(freelancer, invoices: list[dict],
                                 timing: dict | None = None) -> str:
    """One freelancer's attributed invoice lines as CSV — one row per
    invoice, in the same id order the text view prints them.

    *freelancer* is the `get_freelancer()` row (sqlite row or dict)
    and *invoices* are that freelancer's attributed invoices in a
    real state (drafts and voids excluded, exactly like the text
    view), each carrying the `paid_cents` / `outstanding_cents` the
    text lines print — the same dicts `freelancer show` builds from
    `db.list_invoices()` plus the payment ledger. The columns mirror
    what the text lines print: the invoice id, client, currency,
    amount, collected, outstanding, and status — with the freelancer
    id and name on every row so the file stands alone.

    Pass the same per-currency timing map the text view joins onto
    its earnings lines (the `agency_summary()` rows keyed by
    currency) and each row also carries that invoice's currency
    timing: the status (due / overdue / upcoming / settled /
    no schedule) in ``payout_status`` and the date it refers to in
    ``payout_date`` — the missed run date when overdue, the next
    payout date when due or upcoming, empty for settled / no
    schedule. An invoice in a currency with no timing entry carries
    empty cells rather than a misleading status. Without ``timing``
    both columns stay empty, so a bare
    ``freelancer_show_invoices_csv(f, invoices)`` call is unchanged
    apart from the two new (empty) columns.

    Free-text cells (freelancer name, client) are neutralized
    against CSV formula injection (see `_csv_cell`). A freelancer
    with no attributed invoices exports a header-only CSV. The
    recorded payouts have their own export
    (`freelancer_show_payouts_csv`). Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(FREELANCER_SHOW_INVOICES_CSV_COLUMNS)
    for inv in sorted(invoices, key=lambda i: i["id"]):
        currency = inv["currency"]
        status = ""
        payout_date = ""
        if timing is not None and currency:
            t = timing.get(currency, {})
            status = t.get("payout_status") or ""
            payout_date = _payout_date_for(status, t)
        w.writerow([_csv_cell(v) for v in [
            freelancer["id"], freelancer["name"],
            inv["id"], inv["client_name"], currency,
            _units(inv["amount_cents"]), _units(inv["paid_cents"]),
            _units(inv["outstanding_cents"]), inv["status"],
            status, payout_date,
        ]])
    return buf.getvalue()


FREELANCER_SHOW_PAYOUTS_CSV_COLUMNS = [
    "freelancer_id", "freelancer", "payout_id", "currency", "amount",
    "paid_at", "method", "note",
    "payout_status", "payout_date",
]


def freelancer_show_payouts_csv(freelancer, payouts: list[dict],
                                timing: dict | None = None) -> str:
    """One freelancer's recorded payouts as CSV — one row per payout,
    in the same newest-first order the text view prints them.

    *freelancer* is the `get_freelancer()` row (sqlite row or dict)
    and *payouts* are that freelancer's `db.list_payouts()` dicts.
    The columns mirror what the text lines print: the payout id,
    currency, amount, the date it was paid, and the method and note
    when set (empty when unset, exactly like the text lines omitting
    them) — with the freelancer id and name on every row so the file
    stands alone. The date is the full stored `paid_at` value, like
    the `payout list` CSV export; the text view truncates it to the
    date for display.

    Pass the same per-currency timing map the text view joins onto
    its earnings lines (the `agency_summary()` rows keyed by
    currency) and each row also carries that payout's currency
    timing: the status (due / overdue / upcoming / settled /
    no schedule) in ``payout_status`` and the date it refers to in
    ``payout_date`` — the missed run date when overdue, the next
    payout date when due or upcoming, empty for settled / no
    schedule. A payout in a currency with no timing entry carries
    empty cells rather than a misleading status. Without ``timing``
    both columns stay empty, so a bare
    ``freelancer_show_payouts_csv(f, payouts)`` call is unchanged
    apart from the two new (empty) columns.

    Free-text cells (freelancer name, method, note) are neutralized
    against CSV formula injection (see `_csv_cell`). A freelancer
    with no recorded payouts exports a header-only CSV. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(FREELANCER_SHOW_PAYOUTS_CSV_COLUMNS)
    for p in payouts:
        currency = p["currency"]
        status = ""
        payout_date = ""
        if timing is not None and currency:
            t = timing.get(currency, {})
            status = t.get("payout_status") or ""
            payout_date = _payout_date_for(status, t)
        w.writerow([_csv_cell(v) for v in [
            freelancer["id"], freelancer["name"],
            p["id"], currency,
            _units(p["amount_cents"]), p["paid_at"],
            p["method"] or "", p["note"] or "",
            status, payout_date,
        ]])
    return buf.getvalue()


PAYMENT_CSV_COLUMNS = [
    "payment_id", "invoice_id", "client", "project", "paid_at",
    "method", "amount", "currency", "note",
    "payout_status", "payout_date",
]


def freelancer_earnings(db: DB, freelancer_id: int | None = None) -> list[dict]:
    """Per-freelancer billed / collected / outstanding, per currency.

    *Billed* is the sum of amount_cents over the freelancer's attributed
    invoices in a real state — drafts (not yet bills) and voids (cancelled)
    are excluded. *Collected* is the payment-ledger sum recorded against
    those invoices; *outstanding* is billed minus collected. Currencies
    are never mixed: a freelancer with invoices in two currencies gets
    one row per currency, sorted with the largest collected total first.

    Each row also carries the payout-ledger totals for its currency:
    *paid_out_cents* (what the agency has recorded as paid to the
    freelancer) and *still_owed_cents* (collected minus paid out — the
    agency's remaining bookkeeping balance with them). Rows with no
    currency (a freelancer with no billable invoices) report zero
    payouts.

    When the freelancer has a revenue split set (*split_pct*), each row
    also carries *expected_payout_cents* — the freelancer's share of
    what was collected in that currency (collected × split, half-up
    to the cent) — and *still_due_to_freelancer_cents* (expected minus
    paid out). Without a split, both fields are None: the payout
    guard remains "you cannot pay out money you have not received",
    and splits are bookkeeping, not an approval of the amount.

    Every roster freelancer appears, even with no billable invoices (a
    single row with currency None and zero amounts). Unattributed
    invoices belong to nobody and are not counted anywhere. Read-only.

    Pass freelancer_id to get just one freelancer's rows; raises
    ValueError when the freelancer does not exist.
    """
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        raise ValueError(f"no freelancer #{freelancer_id}")
    cur = db.conn.execute(
        """SELECT f.id AS freelancer_id, f.name AS freelancer_name,
                  f.email, f.phone, f.split_pct,
                  i.currency,
                  COUNT(i.id) AS invoice_count,
                  COALESCE(SUM(i.amount_cents), 0) AS invoiced_cents,
                  COALESCE(SUM(
                      (SELECT COALESCE(SUM(p.amount_cents), 0)
                       FROM payments p WHERE p.invoice_id = i.id)
                  ), 0) AS collected_cents
           FROM freelancers f
           LEFT JOIN invoices i
             ON i.freelancer_id = f.id
            AND i.status NOT IN ('draft', 'void')
           WHERE f.id = COALESCE(?, f.id)
           GROUP BY f.id, i.currency
           ORDER BY f.name ASC""",
        (freelancer_id,),
    )
    rows = []
    for r in cur.fetchall():
        d = dict(r)
        d["outstanding_cents"] = d["invoiced_cents"] - d["collected_cents"]
        # Payout ledger for the row's currency (NULL-currency rows have
        # no billable invoices, so they report zero payouts).
        cur2 = d["currency"]
        d["paid_out_cents"] = (db.paid_out_cents(d["freelancer_id"], cur2)
                               if cur2 else 0)
        d["still_owed_cents"] = d["collected_cents"] - d["paid_out_cents"]
        # Revenue-split share of what was collected in this currency
        # (None when the freelancer has no split set).
        split = d["split_pct"]
        if split is None:
            d["expected_payout_cents"] = None
            d["still_due_to_freelancer_cents"] = None
        else:
            d["expected_payout_cents"] = (
                pct_of_cents(d["collected_cents"], split) if cur2 else 0)
            d["still_due_to_freelancer_cents"] = (
                d["expected_payout_cents"] - d["paid_out_cents"])
        rows.append(d)
    rows.sort(key=lambda r: (-r["collected_cents"], r["freelancer_name"],
                             r["currency"] or ""))
    return rows


def payout_suggestions(db: DB, freelancer_id: int | None = None,
                       currency: str | None = None) -> list[dict]:
    """What to pay each freelancer next, per currency (read-only).

    A suggestion is derived, never stored, and never transfers money —
    record it with `payout record`, which still enforces its own guard
    (you cannot pay out money you have not received).

    For a freelancer with a revenue split set, the suggestion is their
    still-due share: expected share of what was collected minus payouts
    already recorded, floored at zero and never above what the agency
    still holds for them (collected minus paid out — the payout guard's
    ceiling). A freelancer already paid their full share, or paid past
    it (the guard allows paying past the share, up to what was
    collected), gets no suggestion row: they are settled, not owed.

    A freelancer with no split set has no share to suggest, so their
    row carries suggested_cents None and reports what the agency still
    holds for them (available_cents) instead — the caller decides the
    amount, or sets a split with `freelancer set-split` first.

    Only actionable rows are returned: a freelancer with no billable
    invoices, or nothing left to pay, produces no row. Rows are sorted
    with the largest suggestion first. Pass freelancer_id to restrict
    to one freelancer; raises ValueError when they do not exist. Pass
    currency to restrict to one currency (case-insensitive code,
    surrounding space ignored, a blank code is no restriction — the
    same discipline the list filters use), so `payout suggest
    --currency EUR` previews exactly what `payout settle --currency
    EUR` would record.
    """
    code = (currency or "").strip().upper()
    rows = []
    for e in freelancer_earnings(db, freelancer_id):
        if not e["currency"]:
            continue  # no billable invoices: nothing to suggest
        if code and e["currency"].strip().upper() != code:
            continue
        available = e["still_owed_cents"]
        if e["split_pct"] is None:
            suggested = None
            if available <= 0:
                continue
        else:
            suggested = min(max(e["still_due_to_freelancer_cents"], 0),
                            available)
            if suggested <= 0:
                continue  # settled (or paid past the share)
        rows.append({
            "freelancer_id": e["freelancer_id"],
            "freelancer_name": e["freelancer_name"],
            "currency": e["currency"],
            "split_pct": e["split_pct"],
            "collected_cents": e["collected_cents"],
            "paid_out_cents": e["paid_out_cents"],
            "expected_payout_cents": e["expected_payout_cents"],
            "available_cents": available,
            "suggested_cents": suggested,
        })
    rows.sort(key=lambda r: (-(r["suggested_cents"]
                               if r["suggested_cents"] is not None
                               else r["available_cents"]),
                             r["freelancer_name"], r["currency"]))
    return rows


def agency_summary(db: DB, freelancer_id: int | None = None,
                   as_of: str | date | None = None,
                   currency: str | None = None) -> list[dict]:
    """Whole-book agency view: one row per freelancer per currency.

    Each row is a `freelancer_earnings()` row (billed / collected /
    outstanding / paid out / still owed, plus the split share fields when
    a split is set) enriched with *suggested_cents* — the
    `payout_suggestions()` figure for that freelancer and currency, or
    None when there is no share suggestion (no split set, settled, paid
    past the share, or no billable invoices) — and with payout timing:
    the freelancer's schedule (*payout_cadence* / *payout_day*,
    *next_payout_date*) and a per-currency *payout_status* derived from
    the same rules as `payout_due()` and `payout_overdue()` as of
    *as_of* (default today): ``overdue`` (a missed run still owed, with
    its *missed_payout_date*), ``due`` (the pay run has arrived),
    ``upcoming`` (scheduled, actionable, next date still ahead),
    ``no schedule`` (no schedule set, so nothing can be due), or
    ``settled`` (scheduled, but nothing actionable left — settled, paid
    past the share, or nothing collected). Rows with no billable
    invoices carry the schedule fields but no status (currency None:
    there is no per-currency row to be due or overdue). Freelancers
    with no billable invoices appear as a single row with currency
    None and zero amounts, same as `freelancer_earnings()`. Read-only.

    This is the view `payout suggest` and `freelancer show` cannot give
    on their own: suggest lists only actionable rows, and show covers
    one freelancer at a time. Pass freelancer_id to restrict to one
    freelancer; raises ValueError when they do not exist. Pass
    *currency* to restrict to one currency (case-insensitive,
    surrounding space ignored; a blank code is no restriction, the
    same discipline the ledger list filters use) — freelancers with
    no billable invoices in that currency drop out entirely, since
    their currency-None row is not in it.
    """
    sugg = {(s["freelancer_id"], s["currency"]): s
            for s in payout_suggestions(db, freelancer_id)}
    sched = {s["freelancer_id"]: s
             for s in payout_schedule(db, freelancer_id, as_of=as_of)}
    due = {(r["freelancer_id"], r["currency"])
           for r in payout_due(db, freelancer_id, as_of=as_of)}
    overdue = {(r["freelancer_id"], r["currency"]):
               r["missed_payout_date"]
               for r in payout_overdue(db, freelancer_id, as_of=as_of)}
    rows = []
    for e in freelancer_earnings(db, freelancer_id):
        row = dict(e)
        s = sugg.get((e["freelancer_id"], e["currency"]))
        row["suggested_cents"] = (s["suggested_cents"] if s else None)
        sch = sched.get(e["freelancer_id"])
        row["payout_cadence"] = (sch["payout_cadence"] if sch else None)
        row["payout_day"] = sch["payout_day"] if sch else None
        row["next_payout_date"] = (sch["next_payout_date"]
                                   if sch else None)
        key = (e["freelancer_id"], e["currency"])
        if not e["currency"]:
            row["payout_status"] = None
            row["missed_payout_date"] = None
        elif key in overdue:
            row["payout_status"] = "overdue"
            row["missed_payout_date"] = overdue[key]
        elif key in due:
            row["payout_status"] = "due"
            row["missed_payout_date"] = None
        elif row["next_payout_date"] is None:
            row["payout_status"] = "no schedule"
            row["missed_payout_date"] = None
        elif key in sugg:
            row["payout_status"] = "upcoming"
            row["missed_payout_date"] = None
        else:
            row["payout_status"] = "settled"
            row["missed_payout_date"] = None
        rows.append(row)
    code = (currency or "").strip().upper()
    if code:
        rows = [r for r in rows
                if (r["currency"] or "").strip().upper() == code]
    return rows


def agency_summary_totals(db: DB, freelancer_id: int | None = None,
                          as_of: str | date | None = None,
                          currency: str | None = None
                          ) -> dict[str, dict]:
    """Per-currency totals across the agency summary, with payout timing.

    One entry per currency in `agency_summary()` (freelancers with no
    billable invoices carry no currency and contribute nothing): the
    money totals summed across the roster (invoiced / collected /
    outstanding / paid out / still owed, plus the suggested total and
    *has_suggested* when any freelancer still has a share due), and a
    payout-timing rollup derived from the rows' own *payout_status*
    values — no new rules. The rollup reports the single most urgent
    status in the currency: ``overdue`` beats ``due`` beats
    ``upcoming``; *payout_freelancers* counts the freelancers in that
    status, *missed_payout_date* is the earliest missed run among the
    overdue rows, and *next_payout_date* is the earliest next run
    among the due / upcoming rows. When nothing is actionable and
    every row agrees, the rollup is that shared status (``settled``
    or ``no schedule``); when nothing is actionable and the rows
    disagree — some settled, some unscheduled — no single status
    describes the currency, so *payout_status* is None and the CLI
    prints no timing on that TOTALS line rather than a misleading
    one. Read-only, like the summary itself.
    """
    totals: dict[str, dict] = {}
    for r in agency_summary(db, freelancer_id, as_of=as_of,
                            currency=currency):
        cur = r["currency"]
        if not cur:
            continue
        t = totals.setdefault(cur, {
            "invoiced_cents": 0, "collected_cents": 0,
            "outstanding_cents": 0, "paid_out_cents": 0,
            "still_owed_cents": 0, "suggested_cents": 0,
            "has_suggested": False,
            "_status_rows": {},
        })
        t["invoiced_cents"] += r["invoiced_cents"]
        t["collected_cents"] += r["collected_cents"]
        t["outstanding_cents"] += r["outstanding_cents"]
        t["paid_out_cents"] += r["paid_out_cents"]
        t["still_owed_cents"] += r["still_owed_cents"]
        if r["suggested_cents"] is not None:
            t["suggested_cents"] += r["suggested_cents"]
            t["has_suggested"] = True
        t["_status_rows"].setdefault(r["payout_status"], []).append(r)
    for t in totals.values():
        grouped = t.pop("_status_rows")
        for status in ("overdue", "due", "upcoming"):
            rows = grouped.get(status)
            if rows:
                t["payout_status"] = status
                t["payout_freelancers"] = len(rows)
                if status == "overdue":
                    t["missed_payout_date"] = min(
                        r["missed_payout_date"] for r in rows)
                    t["next_payout_date"] = None
                else:
                    t["missed_payout_date"] = None
                    t["next_payout_date"] = min(
                        r["next_payout_date"] for r in rows)
                break
        else:
            left = [s for s in ("settled", "no schedule") if grouped.get(s)]
            if len(left) == 1:
                t["payout_status"] = left[0]
                t["payout_freelancers"] = len(grouped[left[0]])
            else:
                t["payout_status"] = None
                t["payout_freelancers"] = None
            t["missed_payout_date"] = None
            t["next_payout_date"] = None
    return totals


AGENCY_SUMMARY_CSV_COLUMNS = [
    "freelancer_id", "freelancer_name", "currency", "split_pct",
    "billed", "collected", "outstanding", "paid_out", "still_owed",
    "suggested", "payout_status", "payout_date",
]


def _payout_date_for(status: str | None, row: dict) -> str:
    """The date a payout status refers to (\"\" when it refers to none)."""
    if status == "overdue":
        return row.get("missed_payout_date") or ""
    if status in ("due", "upcoming"):
        return row.get("next_payout_date") or ""
    return ""


def agency_summary_csv(rows: list[dict],
                       totals: dict[str, dict] | None = None) -> str:
    """The whole-book agency view as CSV — one row per freelancer per
    currency, then one TOTALS row per currency when *totals* is given.

    Each row carries the same money the text summary prints (billed /
    collected / outstanding / paid out / still owed, plus the suggested
    payout where one exists) and the row's own payout timing: the
    status (due / overdue / upcoming / settled / no schedule) in
    ``payout_status`` and the date it refers to in ``payout_date`` —
    the missed run date when overdue, the next payout date when due
    or upcoming, empty for settled / no schedule. The rows already
    carry their timing (see `agency_summary()`), so no timing map is
    needed and a bare ``agency_summary_csv(rows)`` is complete apart
    from the TOTALS rows. Freelancers with no billable invoices get
    one row with an empty currency, zero amounts, and empty timing
    cells rather than being dropped. Each TOTALS row carries the same
    rollup timing the text summary prints on its TOTALS lines — the
    most urgent status across the roster for that currency, with the
    missed or next date; a mixed settled / no-schedule currency
    carries empty timing cells rather than a misleading status.
    Free-text cells (freelancer names) are neutralized against CSV
    formula injection (see `_csv_cell`). Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(AGENCY_SUMMARY_CSV_COLUMNS)
    for r in rows:
        status = r.get("payout_status") or ""
        w.writerow([_csv_cell(v) for v in [
            r["freelancer_id"], r["freelancer_name"],
            r["currency"] or "",
            "" if r["split_pct"] is None else r["split_pct"],
            _units(r["invoiced_cents"]), _units(r["collected_cents"]),
            _units(r["outstanding_cents"]), _units(r["paid_out_cents"]),
            _units(r["still_owed_cents"]),
            ("" if r["suggested_cents"] is None
             else _units(r["suggested_cents"])),
            status, _payout_date_for(status, r),
        ]])
    if totals:
        for cur in sorted(totals):
            t = totals[cur]
            status = t.get("payout_status") or ""
            w.writerow([_csv_cell(v) for v in [
                "", "TOTALS", cur, "",
                _units(t["invoiced_cents"]), _units(t["collected_cents"]),
                _units(t["outstanding_cents"]),
                _units(t["paid_out_cents"]),
                _units(t["still_owed_cents"]),
                (_units(t["suggested_cents"]) if t["has_suggested"]
                 else ""),
                status, _payout_date_for(status, t),
            ]])
    return buf.getvalue()


def next_payout_date(cadence: str | None, day: int | None,
                     as_of: str | date | None = None) -> date | None:
    """Next payout date for a schedule, on or after as_of (today).

    Weekly: the next date whose ISO weekday (Monday=1 .. Sunday=7)
    equals day — today itself when today is the payout day. Monthly:
    the next date whose day-of-month equals day, clamped to the
    month's last day (a day-31 schedule pays on Feb 28/29). None when
    no schedule is set. Pure — no database access, so callers can
    project any date. Raises ValueError on an invalid schedule (the
    same rule `db._validate_payout_schedule` enforces on write).
    """
    if cadence is None:
        return None
    _validate_payout_schedule(cadence, day)
    today = _as_date(as_of) if as_of else date.today()
    if cadence == "weekly":
        delta = (day - today.isoweekday()) % 7
        return today + timedelta(days=delta)
    # Monthly: this month's clamped day if it has not passed, else
    # next month's clamped day.
    last = calendar.monthrange(today.year, today.month)[1]
    candidate = date(today.year, today.month, min(day, last))
    if candidate >= today:
        return candidate
    year = today.year + (1 if today.month == 12 else 0)
    month = 1 if today.month == 12 else today.month + 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last))


def payout_schedule(db: DB, freelancer_id: int | None = None,
                    as_of: str | date | None = None) -> list[dict]:
    """Per-freelancer payout schedules (read-only).

    One row per roster freelancer: their schedule (cadence/day, both
    None when unset) and the next payout date derived from it — None
    when no schedule is set. Rows sort by next payout date (scheduled
    first, earliest first; unscheduled last), then name. Pass
    freelancer_id to restrict to one freelancer; raises ValueError
    when they do not exist. This is a schedule, not a payment: it
    records nothing and never moves money — `payout settle` still
    records the actual payouts.
    """
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        raise ValueError(f"no freelancer #{freelancer_id}")
    rows = []
    for f in db.list_freelancers():
        if freelancer_id is not None and f["id"] != freelancer_id:
            continue
        nxt = next_payout_date(f["payout_cadence"], f["payout_day"],
                               as_of=as_of)
        rows.append({
            "freelancer_id": f["id"],
            "freelancer_name": f["name"],
            "payout_cadence": f["payout_cadence"],
            "payout_day": f["payout_day"],
            "next_payout_date": nxt.isoformat() if nxt else None,
        })
    rows.sort(key=lambda r: (r["next_payout_date"] is None,
                             r["next_payout_date"] or "",
                             r["freelancer_name"]))
    return rows


def payout_due(db: DB, freelancer_id: int | None = None,
               as_of: str | date | None = None,
               within_days: int = 0,
               currency: str | None = None) -> list[dict]:
    """Payouts due on the agency's pay run (read-only).

    Slices #6 and #9 answered "what do I pay?" and "when do I pay?"
    separately; this joins them: a row per freelancer per currency
    where the freelancer has a payout schedule whose next payout date
    falls on or before the horizon (as_of, default today, plus
    within_days — so `--within-days 7` is this week's pay run) AND
    an actionable payout suggestion row exists for that freelancer
    and currency (a still-due split share, or — with no split set —
    a still-held balance reported as available, never guessed at).

    Freelancers with no schedule set are never due (there is no date
    to be due by), and scheduled freelancers with nothing actionable
    — settled, paid past their share, or nothing collected — produce
    no row: a due date with nothing to pay is not a payout. Rows
    sort by next payout date (earliest first), then largest amount
    first, then name. Pass freelancer_id to restrict to one
    freelancer; raises ValueError for an unknown freelancer or a
    negative within_days. Pass currency to restrict to one currency
    (case-insensitive code, surrounding space ignored, a blank code
    is no restriction — the same discipline the list filters use),
    so `payout due --currency EUR` previews exactly what
    `payout settle-due --currency EUR` would record. Read-only:
    this lists the pay run, it never records it — record it with
    `payout settle-due` (just this pay run) or `payout settle`
    (the whole book).
    """
    if within_days < 0:
        raise ValueError("within_days must be >= 0")
    today = _as_date(as_of) if as_of else date.today()
    horizon = today + timedelta(days=within_days)
    sched = {s["freelancer_id"]: s
             for s in payout_schedule(db, freelancer_id, as_of=as_of)}
    rows = []
    for s in payout_suggestions(db, freelancer_id, currency=currency):
        sch = sched.get(s["freelancer_id"])
        if sch is None or sch["next_payout_date"] is None:
            continue  # unscheduled: no date to be due by
        nxt = date.fromisoformat(sch["next_payout_date"])
        if nxt > horizon:
            continue
        row = dict(s)
        row["payout_cadence"] = sch["payout_cadence"]
        row["payout_day"] = sch["payout_day"]
        row["next_payout_date"] = sch["next_payout_date"]
        rows.append(row)
    amount = lambda r: (r["suggested_cents"]
                        if r["suggested_cents"] is not None
                        else r["available_cents"])
    rows.sort(key=lambda r: (r["next_payout_date"], -amount(r),
                             r["freelancer_name"], r["currency"]))
    return rows


def previous_payout_date(cadence: str | None, day: int | None,
                         as_of: str | date | None = None) -> date | None:
    """Scheduled payout date immediately before `next_payout_date`.

    Weekly: seven days before the next payout date. Monthly: the
    previous month's clamped day (a day-31 schedule's previous date
    after a 30-day month is that month's last day). None when no
    schedule is set. Pure — no database access. Raises ValueError on
    an invalid schedule (the same rule `db._validate_payout_schedule`
    enforces on write).
    """
    nxt = next_payout_date(cadence, day, as_of=as_of)
    if nxt is None:
        return None
    if cadence == "weekly":
        return nxt - timedelta(days=7)
    year = nxt.year - (1 if nxt.month == 1 else 0)
    month = 12 if nxt.month == 1 else nxt.month - 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last))


def payout_overdue(db: DB, freelancer_id: int | None = None,
                   as_of: str | date | None = None,
                   currency: str | None = None) -> list[dict]:
    """Payouts overdue from a missed pay run (read-only).

    `payout_due` only looks forward: the morning after a missed pay
    run it reports "no payouts due", even though money is still owed
    past a pay date. This looks backward instead: a row per freelancer
    per currency where the freelancer has a schedule whose next payout
    date is still ahead, whose most recent scheduled payout date (the
    missed run) has already passed, and who still has an actionable
    payout suggestion — a still-due split share, or — with no split
    set — a still-held balance reported as available, never guessed
    at.

    A freelancer due on the pay-run date itself is due, not overdue
    (they appear in `payout_due`, never here), and a freelancer paid
    at or after the missed run is not overdue either: money collected
    since the last run waits for the next run, it is not a missed one.
    So "overdue" means exactly: a scheduled pay date passed with an
    actionable payout and nothing recorded for that freelancer and
    currency since that date. Unscheduled freelancers are never
    overdue, and settled freelancers produce no row. Rows sort by
    missed payout date (earliest first), then largest amount first,
    then name. Pass freelancer_id to restrict to one freelancer;
    raises ValueError when they do not exist. Pass currency to
    restrict to one currency (case-insensitive code, surrounding
    space ignored, a blank code is no restriction), so
    `payout overdue --currency EUR` previews exactly what
    `payout settle-overdue --currency EUR` would record. Read-only:
    record the
    missed run with `payout settle-overdue` (just the missed runs),
    `payout record` (one amount by hand), or `payout settle` (the
    whole book).
    """
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        raise ValueError(f"no freelancer #{freelancer_id}")
    today = _as_date(as_of) if as_of else date.today()
    sched = {s["freelancer_id"]: s
             for s in payout_schedule(db, freelancer_id, as_of=as_of)}
    rows = []
    for s in payout_suggestions(db, freelancer_id, currency=currency):
        sch = sched.get(s["freelancer_id"])
        if sch is None or sch["next_payout_date"] is None:
            continue  # unscheduled: no date to have missed
        nxt = date.fromisoformat(sch["next_payout_date"])
        if nxt <= today:
            continue  # due on the pay-run date: in `payout due`
        missed = previous_payout_date(sch["payout_cadence"],
                                      sch["payout_day"], as_of=as_of)
        paid_since = any(
            (p["currency"] or "").strip().upper()
            == (s["currency"] or "").strip().upper()
            and p["paid_at"][:10] >= missed.isoformat()
            for p in db.list_payouts(s["freelancer_id"]))
        if paid_since:
            continue  # paid at/after the missed run: next run's turn
        row = dict(s)
        row["payout_cadence"] = sch["payout_cadence"]
        row["payout_day"] = sch["payout_day"]
        row["next_payout_date"] = sch["next_payout_date"]
        row["missed_payout_date"] = missed.isoformat()
        rows.append(row)
    amount = lambda r: (r["suggested_cents"]
                        if r["suggested_cents"] is not None
                        else r["available_cents"])
    rows.sort(key=lambda r: (r["missed_payout_date"], -amount(r),
                             r["freelancer_name"], r["currency"]))
    return rows


def payout_suggestion_timing(db: DB, freelancer_id: int | None = None,
                             as_of: str | date | None = None
                             ) -> dict[tuple[int, str], dict]:
    """Payout timing for each actionable suggestion row (read-only).

    One entry per (freelancer_id, currency) in `payout_suggestions()`:
    the *payout_status* derived from the exact `payout_due()` /
    `payout_overdue()` rules as of *as_of* (default: today) —
    ``overdue`` (a missed run still owed, with its
    *missed_payout_date*), ``due`` (the pay run has arrived),
    ``upcoming`` (scheduled, actionable, next date still ahead), or
    ``no schedule`` (no schedule set, so nothing can be due) — plus
    the freelancer's *next_payout_date* (None when unscheduled). A
    suggestion row is actionable by construction, so ``settled`` never
    appears here, unlike `agency_summary()`, which also covers settled
    rows. This is the timing `payout suggest` appends to each line, so
    the answer to "what do I pay next" also answers "does it need
    paying now" without cross-checking `payout due` and
    `payout overdue`. Pass freelancer_id to restrict to one freelancer;
    raises ValueError for an unknown freelancer or an invalid as_of.
    Read-only.
    """
    sugg = payout_suggestions(db, freelancer_id)
    sched = {s["freelancer_id"]: s
             for s in payout_schedule(db, freelancer_id, as_of=as_of)}
    due = {(r["freelancer_id"], r["currency"])
           for r in payout_due(db, freelancer_id, as_of=as_of)}
    overdue = {(r["freelancer_id"], r["currency"]):
               r["missed_payout_date"]
               for r in payout_overdue(db, freelancer_id, as_of=as_of)}
    timing: dict[tuple[int, str], dict] = {}
    for s in sugg:
        key = (s["freelancer_id"], s["currency"])
        sch = sched.get(s["freelancer_id"])
        nxt = sch["next_payout_date"] if sch else None
        if key in overdue:
            status, missed = "overdue", overdue[key]
        elif key in due:
            status, missed = "due", None
        elif nxt is None:
            status, missed = "no schedule", None
        else:
            status, missed = "upcoming", None
        timing[key] = {"payout_status": status,
                       "next_payout_date": nxt,
                       "missed_payout_date": missed}
    return timing


def payout_schedule_timing(db: DB, freelancer_id: int | None = None,
                             as_of: str | date | None = None
                             ) -> dict[int, dict]:
    """Payout timing for each roster freelancer (read-only).

    One entry per freelancer id in `agency_summary()`, rolled up
    across that freelancer's currencies with the same precedence
    `agency_summary_totals()` uses per currency — no new rules:
    ``overdue`` beats ``due`` beats ``upcoming``; *payout_currencies*
    counts the currency rows in the winning status,
    *missed_payout_date* is the earliest missed run among the
    overdue rows, and *next_payout_date* is the earliest next run
    among the due / upcoming rows. When nothing is actionable and
    every currency agrees, the rollup is that shared status
    (``settled`` or ``no schedule``); when nothing is actionable and
    the currencies disagree — some settled, some unscheduled — no
    single status describes the freelancer, so *payout_status* is
    None and the CLI prints no timing on that schedule line rather
    than a misleading one. Freelancers with no billable invoices
    carry no currency row in the summary and get no entry, matching
    `freelancer show`. This is the timing `payout schedule` appends
    to each line, so the roster's pay-run view also answers \"does
    this freelancer need paying now\" without cross-checking `payout
    due` and `payout overdue`. Pass freelancer_id to restrict to one
    freelancer; raises ValueError for an unknown freelancer or an
    invalid as_of. Read-only.
    """
    grouped: dict[int, dict[str, list]] = {}
    for r in agency_summary(db, freelancer_id, as_of=as_of):
        if not r["currency"]:
            continue
        grouped.setdefault(r["freelancer_id"], {}).setdefault(
            r["payout_status"], []).append(r)
    timing: dict[int, dict] = {}
    for fid, by_status in grouped.items():
        entry = {"payout_status": None, "payout_currencies": None,
                 "missed_payout_date": None, "next_payout_date": None}
        for status in ("overdue", "due", "upcoming"):
            rows = by_status.get(status)
            if rows:
                entry["payout_status"] = status
                entry["payout_currencies"] = len(rows)
                if status == "overdue":
                    entry["missed_payout_date"] = min(
                        r["missed_payout_date"] for r in rows)
                else:
                    entry["next_payout_date"] = min(
                        r["next_payout_date"] for r in rows)
                break
        else:
            left = [s for s in ("settled", "no schedule")
                    if by_status.get(s)]
            if len(left) == 1:
                entry["payout_status"] = left[0]
                entry["payout_currencies"] = len(by_status[left[0]])
        timing[fid] = entry
    return timing


def payments_csv(db: DB, timing: dict | None = None) -> str:
    """The full payment ledger as CSV — every recorded payment,
    including payments against invoices that are now paid in full,
    so the export reconciles against bank statements.

    Free-text cells (client, project, method, note) are neutralized
    against CSV formula injection (see `_csv_cell`).

    Pass the same per-(freelancer, currency) agency-summary timing
    map the text report joins onto its \"by freelancer\" lines and
    each row also carries the attributed freelancer's payout timing:
    the status (due / overdue / upcoming / settled / no schedule)
    in ``payout_status`` and the date it refers to in
    ``payout_date`` — the missed run date when overdue, the next
    payout date when due or upcoming, empty for settled / no
    schedule. The join is through the payment's invoice: its
    attribution and its currency, so a payment in EUR carries the
    freelancer's EUR timing, not the USD one. Payments on
    unassigned invoices and freelancers with no timing entry carry
    empty cells rather than a misleading status. Without ``timing``
    both columns stay empty, so a bare ``payments_csv(db)`` call is
    unchanged apart from the two new (empty) columns.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(PAYMENT_CSV_COLUMNS)
    for p in db.all_payments():
        status = ""
        payout_date = ""
        if timing is not None:
            t = timing.get((p.get("freelancer_id"), p["currency"]), {})
            status = t.get("payout_status") or ""
            if status == "overdue":
                payout_date = t.get("missed_payout_date") or ""
            elif status in ("due", "upcoming"):
                payout_date = t.get("next_payout_date") or ""
        w.writerow([_csv_cell(v) for v in [
            p["id"], p["invoice_id"], p["client_name"],
            p["project_title"], p["paid_at"], p["method"],
            _units(p["amount_cents"]), p["currency"], p["note"] or "",
            status, payout_date,
        ]])
    return buf.getvalue()


PAYOUT_CSV_COLUMNS = [
    "payout_id", "freelancer", "currency", "amount", "paid_at",
    "method", "note",
    "payout_status", "payout_date",
]


def payouts_csv(rows: list[dict], timing: dict | None = None) -> str:
    """The payout ledger as CSV — one row per recorded payout.

    *rows* are `db.list_payouts()` dicts, newest first. Free-text
    cells (freelancer name, method, note) are neutralized against
    CSV formula injection (see `_csv_cell`).

    Pass the same per-freelancer timing map `payout list` appends to
    its text lines (`payout_schedule_timing()`, keyed by freelancer
    id) and each freelancer's newest payout row also carries their
    payout timing: the status (due / overdue / upcoming / settled /
    no schedule) in ``payout_status`` and the date it refers to in
    ``payout_date`` — the missed run date when overdue, the next
    payout date when due or upcoming, empty for settled / no
    schedule. The timing appears once per freelancer, on their
    newest row — older rows carry empty cells, exactly like the
    text list. A freelancer with no timing entry (no billable
    invoices, or a mixed settled / no-schedule rollup with no
    single status) carries empty cells rather than a misleading
    status. Without ``timing`` both columns stay empty, so a bare
    ``payouts_csv(rows)`` call is unchanged apart from the two new
    (empty) columns. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(PAYOUT_CSV_COLUMNS)
    seen: set[int] = set()
    for p in rows:
        status = ""
        payout_date = ""
        fid = p["freelancer_id"]
        if timing is not None and fid not in seen:
            # Newest-first rows: the first row per freelancer is
            # their most recent payout, so the timing appears once.
            seen.add(fid)
            t = timing.get(fid, {})
            status = t.get("payout_status") or ""
            payout_date = _payout_date_for(status, t)
        w.writerow([_csv_cell(v) for v in [
            p["id"], p["freelancer_name"], p["currency"],
            _units(p["amount_cents"]), p["paid_at"],
            p["method"] or "", p["note"] or "",
            status, payout_date,
        ]])
    return buf.getvalue()


PAY_RUN_CSV_COLUMNS = [
    "freelancer_id", "freelancer", "currency", "suggested",
    "available", "payout_cadence", "payout_day", "next_payout_date",
    "missed_payout_date",
]


def pay_run_csv(rows: list[dict]) -> str:
    """The pay run as CSV — one row per `payout_due` / `payout_overdue`
    row, in the same order the text lists print them.

    *rows* are `payout_due()` or `payout_overdue()` dicts. The columns
    mirror what the text lists print: the freelancer, the currency,
    the amount to pay — the still-due split share in ``suggested``
    (empty when no split is set: the text list prints the still-held
    balance instead, labeled as available, and the ``available``
    column carries it either way) — and the schedule the text line
    shows in parentheses (``payout_cadence`` / ``payout_day``) with
    the ``next_payout_date`` it is due on. Overdue rows also carry
    the ``missed_payout_date`` the text line prints; due rows carry
    an empty cell there rather than an invented missed date.

    Free-text cells (freelancer name) are neutralized against CSV
    formula injection (see `_csv_cell`). An empty pay run exports a
    header-only CSV. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(PAY_RUN_CSV_COLUMNS)
    for r in rows:
        w.writerow([_csv_cell(v) for v in [
            r["freelancer_id"], r["freelancer_name"], r["currency"],
            _units(r["suggested_cents"])
            if r["suggested_cents"] is not None else "",
            _units(r["available_cents"]),
            r["payout_cadence"], r["payout_day"],
            r["next_payout_date"],
            r.get("missed_payout_date") or "",
        ]])
    return buf.getvalue()


PAYOUT_SUGGESTIONS_CSV_COLUMNS = [
    "freelancer_id", "freelancer", "currency", "suggested",
    "available", "collected", "paid_out", "split_pct",
    "payout_status", "payout_date",
]


def payout_suggestions_csv(rows: list[dict],
                           timing: dict | None = None) -> str:
    """The payout suggestions as CSV — one row per `payout_suggest`
    row, in the same order the text list prints them.

    *rows* are `payout_suggestions()` dicts. The columns mirror what
    the text list prints: the freelancer, the currency, the amount to
    pay — the still-due split share in ``suggested`` (empty when no
    split is set: the text list prints the still-held balance
    instead, labeled as available, and the ``available`` column
    carries it either way) — plus the money the text line shows in
    parentheses (``collected`` and ``paid_out``) and the ``split_pct``
    the share was derived from (empty when no split is set).

    Pass the same per-(freelancer, currency) timing map the text
    list joins onto its lines (`payout_suggestion_timing()`) and each
    row also carries that timing: the status (due / overdue /
    upcoming / no schedule) in ``payout_status`` and the date it
    refers to in ``payout_date`` — the missed run date when overdue,
    the next payout date when due or upcoming, empty for no schedule.
    A suggestion row is actionable by construction, so ``settled``
    never appears here. Without ``timing`` both columns stay empty,
    so a bare ``payout_suggestions_csv(rows)`` call is unchanged
    apart from the two new (empty) columns.

    Free-text cells (freelancer name) are neutralized against CSV
    formula injection (see `_csv_cell`). An empty suggestion list
    exports a header-only CSV. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(PAYOUT_SUGGESTIONS_CSV_COLUMNS)
    for r in rows:
        status = ""
        payout_date = ""
        if timing is not None:
            t = timing.get((r["freelancer_id"], r["currency"]), {})
            status = t.get("payout_status") or ""
            if status == "overdue":
                payout_date = t.get("missed_payout_date") or ""
            elif status in ("due", "upcoming"):
                payout_date = t.get("next_payout_date") or ""
        w.writerow([_csv_cell(v) for v in [
            r["freelancer_id"], r["freelancer_name"], r["currency"],
            _units(r["suggested_cents"])
            if r["suggested_cents"] is not None else "",
            _units(r["available_cents"]),
            _units(r["collected_cents"]),
            _units(r["paid_out_cents"]),
            "" if r["split_pct"] is None else r["split_pct"],
            status, payout_date,
        ]])
    return buf.getvalue()


PAYOUT_SCHEDULE_CSV_COLUMNS = [
    "freelancer_id", "freelancer", "payout_cadence", "payout_day",
    "next_payout_date", "payout_status", "payout_date",
]


def payout_schedule_csv(rows: list[dict],
                        timing: dict | None = None) -> str:
    """The payout schedules as CSV — one row per `payout_schedule`
    row, in the same order the text list prints them.

    *rows* are `payout_schedule()` dicts. The columns mirror what the
    text list prints: the freelancer, the schedule (``payout_cadence``
    / ``payout_day``) and the derived ``next_payout_date`` — all three
    empty when no schedule is set, exactly like the text list's
    "no schedule set" line.

    Pass the same per-freelancer timing map the text list joins onto
    its lines (`payout_schedule_timing()`) and each row also carries
    that timing: the status (due / overdue / upcoming / settled /
    no schedule) in ``payout_status`` and the date it refers to in
    ``payout_date`` — the missed run date when overdue, the next
    payout date when due or upcoming, empty for settled / no schedule.
    A freelancer whose currencies disagree (some settled, some
    unscheduled) carries no status in the map, so both cells stay
    empty rather than carrying a misleading one; freelancers with no
    billable invoices have no timing entry at all and also carry empty
    cells. Without ``timing`` both columns stay empty, so a bare
    ``payout_schedule_csv(rows)`` call is unchanged apart from the two
    new (empty) columns.

    Free-text cells (freelancer name) are neutralized against CSV
    formula injection (see `_csv_cell`). An empty roster exports a
    header-only CSV. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(PAYOUT_SCHEDULE_CSV_COLUMNS)
    for r in rows:
        status = ""
        payout_date = ""
        if timing is not None:
            t = timing.get(r["freelancer_id"], {})
            status = t.get("payout_status") or ""
            if status == "overdue":
                payout_date = t.get("missed_payout_date") or ""
            elif status in ("due", "upcoming"):
                payout_date = t.get("next_payout_date") or ""
        w.writerow([_csv_cell(v) for v in [
            r["freelancer_id"], r["freelancer_name"],
            r["payout_cadence"] or "",
            "" if r["payout_day"] is None else r["payout_day"],
            r["next_payout_date"] or "",
            status, payout_date,
        ]])
    return buf.getvalue()


CHECK_DUE_CSV_COLUMNS = [
    "invoice_id", "stage", "outcome", "to", "subject",
    "message_channel", "message_to", "note",
]


def check_due_csv(results: list[dict], dry_run: bool = False) -> str:
    """One dunning run as CSV — one row per result `check_due()` returns,
    in the same order the text run prints them.

    The `check-due` run is the one command that prints facts — what was
    sent, what was skipped, what failed — with no spreadsheet form, so
    an operator wiring up cron had no audit artifact of the run beyond
    the terminal scrollback. Each row carries the invoice id, the stage
    (empty when the client has every stage disabled and no stage was
    picked), the outcome (``sent`` / ``would send`` on a dry run /
    ``skipped`` / ``failed``), the recipient, the email subject, the
    SMS/WhatsApp channel and phone when the day-15 escalation also went
    out (or would go out on a dry run), and the reason in ``note`` —
    the skip reason, the send failure, or a message-send failure on an
    otherwise-sent stage. A dry run exports the same rows with the
    ``would send`` outcome, so the preview is archivable exactly like
    the live run.

    Pass ``dry_run=True`` for a preview's rows; a bare
    ``check_due_csv(results)`` call treats every non-skipped,
    non-failed row as sent. Free-text cells (recipient, subject, note)
    are neutralized against CSV formula injection (see `_csv_cell`).
    No results exports a header-only CSV. Read-only: this only formats
    the run's results, it never sends or records anything.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CHECK_DUE_CSV_COLUMNS)
    for r in results:
        if r.get("skipped"):
            outcome = "skipped"
            note = r["skipped"]
        elif r.get("send_error"):
            outcome = "failed"
            note = r["send_error"]
        else:
            outcome = "would send" if dry_run else "sent"
            note = r.get("message_error") or ""
        w.writerow([_csv_cell(v) for v in [
            r["invoice_id"], r.get("stage") or "", outcome,
            r.get("to") or "", r.get("subject") or "",
            r.get("message_channel") or "", r.get("message_to") or "",
            note,
        ]])
    return buf.getvalue()


SETTLE_PAYOUTS_CSV_COLUMNS = [
    "freelancer_id", "freelancer", "currency", "amount", "payout_id",
    "paid_date", "method", "outcome", "pay_run_date", "note",
]


def settle_payouts_csv(results: list[dict],
                       dry_run: bool = False) -> str:
    """One settle run as CSV — one row per suggestion the run
    considered, in the same order the text run prints them.

    The settle commands (`payout settle` / `settle-due` /
    `settle-overdue`) are the last commands that print facts — what
    was recorded, what would be recorded, what was skipped — with no
    spreadsheet form, so an operator wiring up cron had no audit
    artifact of the pay run beyond the terminal scrollback. Each row
    carries the freelancer, the currency, the amount — the still-due
    split share in ``amount`` (empty when no split is set and the
    row was skipped) — the recorded payout's id, paid date, and
    method (empty on a dry run or a skip), the outcome (``settled`` /
    ``would settle`` on a dry run / ``skipped``), the pay-run date
    the row settles — the next payout date for `settle-due`, the
    missed payout date for `settle-overdue`, empty for `settle` —
    and the reason in ``note`` (``no split set`` on a skipped row).

    *results* are dicts the settle commands build as they run: each
    carries ``freelancer_id``, ``freelancer_name``, ``currency``,
    ``amount_cents`` (None when skipped), ``payout_id`` /
    ``paid_date`` / ``method`` (None on a dry run or a skip),
    ``skipped`` (the reason, or None), and ``pay_run_date`` ("" when
    the command has none). Pass ``dry_run=True`` for a preview's
    rows; a bare ``settle_payouts_csv(results)`` call treats every
    non-skipped row as settled. Free-text cells (freelancer name,
    method, note) are neutralized against CSV formula injection (see
    `_csv_cell`). No results exports a header-only CSV. Read-only:
    this only formats the run's results, it never records anything.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(SETTLE_PAYOUTS_CSV_COLUMNS)
    for r in results:
        if r.get("skipped"):
            outcome = "skipped"
            note = r["skipped"]
        else:
            outcome = "would settle" if dry_run else "settled"
            note = ""
        w.writerow([_csv_cell(v) for v in [
            r["freelancer_id"], r["freelancer_name"], r["currency"],
            _units(r["amount_cents"])
            if r.get("amount_cents") is not None else "",
            r.get("payout_id") or "",
            r.get("paid_date") or "",
            r.get("method") or "",
            outcome,
            r.get("pay_run_date") or "",
            note,
        ]])
    return buf.getvalue()


NOTIFY_CSV_COLUMNS = [
    "invoice_id", "client", "channel", "phone", "stage", "outcome",
    "provider_sid",
]


def notify_csv(invoice_id: int, client_name: str, channel: str,
               phone: str, provider_sid: str | None = None,
               dry_run: bool = False) -> str:
    """One manual reminder as CSV — one row for one `invoice notify` run.

    Slices #48–#49 put a CSV export on the dunning run and the settle
    runs, but the manual reminder — `invoice notify`, the one command
    that sends an SMS/WhatsApp message on demand and records it in the
    `message_events` ledger — still printed its result as one text line
    only: an operator who sent a reminder on demand had no audit
    artifact of what went out (which invoice, which client, which
    channel, which phone, the provider's message id) beyond the
    terminal scrollback. Each row carries the invoice id, the client,
    the channel (`sms` / `whatsapp`), the phone, the reminder stage
    (`Manual`, the same stage the detail-page timeline prints), the
    outcome (``sent`` / ``would send`` on a dry run), and the
    provider's message sid (empty on a dry run). It composes with
    `--dry-run`, so the preview is archivable exactly like the live
    send.

    Free-text cells (client name) are neutralized against CSV formula
    injection (see `_csv_cell`). Read-only as a format: this only
    formats the run's result, it never sends or records anything.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(NOTIFY_CSV_COLUMNS)
    w.writerow([_csv_cell(v) for v in [
        invoice_id, client_name, channel, phone, "Manual",
        "would send" if dry_run else "sent",
        provider_sid or "",
    ]])
    return buf.getvalue()


PAYOUT_RECORD_CSV_COLUMNS = [
    "payout_id", "freelancer_id", "freelancer", "currency", "amount",
    "paid_date", "method", "note", "outcome",
]


def payout_record_csv(rec: dict, freelancer_name: str = "") -> str:
    """One manual payout as CSV — one row for one `payout record` run.

    Slice #49 put a CSV export on the settle runs, but the manual
    payout — `payout record`, the one command that records a single
    hand-picked amount through the over-payout guard — still printed
    its result as one text line only: an operator who paid a
    freelancer by hand had no audit artifact of what was recorded
    (which payout, which freelancer, how much, which currency, the
    paid date, the method, the note) beyond the terminal scrollback.
    Each row carries the recorded payout's id, the freelancer id and
    name, the currency, the amount as a plain decimal string, the
    paid date (the first ten characters of the stored timestamp,
    exactly like the text line), the method and note (empty when
    unset), and the outcome (``recorded``).

    *rec* is the dict `DB.record_payout()` returns. Free-text cells
    (freelancer name, method, note) are neutralized against CSV
    formula injection (see `_csv_cell`). Read-only as a format: this
    only formats the recorded payout, it never records anything.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(PAYOUT_RECORD_CSV_COLUMNS)
    w.writerow([_csv_cell(v) for v in [
        rec["id"], rec["freelancer_id"], freelancer_name,
        rec["currency"], _units(rec["amount_cents"]),
        (rec.get("paid_at") or "")[:10],
        rec.get("method") or "",
        rec.get("note") or "",
        "recorded",
    ]])
    return buf.getvalue()


RECORDED_PAYMENT_CSV_COLUMNS = [
    "payment_id", "invoice_id", "client", "currency", "amount",
    "paid_date", "method", "note", "status", "outstanding", "outcome",
]


def recorded_payment_csv(payment: dict, client_name: str = "",
                         currency: str = "", status: str = "",
                         outstanding_cents: int | None = None) -> str:
    """One recorded payment as CSV — one row for one
    `invoice record-payment` / `invoice mark-paid` run.

    Slice #51 put a CSV export on `payout record` and claimed every
    command that records money was now a spreadsheet — but that was
    only the money going out. The two commands that record money
    coming in, `invoice record-payment` (a hand-picked partial or
    full amount) and `invoice mark-paid` (the full outstanding
    balance), still printed their result as one text line only: an
    operator who banked a client's cheque had no audit artifact of
    what was recorded (which payment, which invoice, which client,
    how much, which currency, the method, the note, what was left
    outstanding) beyond the terminal scrollback. Each row carries
    the recorded payment's id, the invoice id, the client, the
    currency, the amount as a plain decimal string, the paid date
    (the first ten characters of the stored timestamp), the method
    and note (empty when unset), the invoice status the payment
    left behind (``paid`` / ``partially-paid``), the outstanding
    balance after it as a plain decimal string, and the outcome
    (``recorded``).

    *payment* is one row of the payment ledger, as `DB.payments()`
    returns it; *status* and *outstanding_cents* are the invoice
    state the payment left behind (empty cells when not passed).
    Free-text cells (client name, method, note) are neutralized
    against CSV formula injection (see `_csv_cell`). Read-only as
    a format: this only formats the recorded payment, it never
    records anything.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(RECORDED_PAYMENT_CSV_COLUMNS)
    w.writerow([_csv_cell(v) for v in [
        payment["id"], payment["invoice_id"], client_name,
        currency, _units(payment["amount_cents"]),
        (payment.get("paid_at") or "")[:10],
        payment.get("method") or "",
        payment.get("note") or "",
        status,
        _units(outstanding_cents)
        if outstanding_cents is not None else "",
        "recorded",
    ]])
    return buf.getvalue()


OPEN_INVOICE_STATUSES = ("sent", "overdue", "partially-paid")


def client_summary(db: DB, client_id: int,
                   as_of: str | date | None = None) -> dict:
    """One client in full: contact row, projects, invoices, totals.

    The library read behind `client show` — the client-side mirror
    of `freelancer_earnings()` / `invoice show`. Returns the client
    row as a dict, the client's projects (id order), every invoice
    on those projects (id order, drafts and voids included so the
    operator sees them, each with paid/outstanding from the payment
    ledger and accrued late fees under contract §3), and one totals
    row per currency. Totals count billable invoices only — drafts
    (not yet bills) and voids (cancelled) are excluded, the same
    convention `freelancer_earnings()` uses; currencies are never
    mixed. Late fees accrue only on open invoices (sent / overdue /
    partially-paid with a balance), projected to *as_of* (default
    today) through the same `late_fee_summary()` the `invoice
    late-fees` view uses, so the totals agree with it invoice by
    invoice. Raises ValueError for an unknown client or a bad
    *as_of* date. Read-only.
    """
    client = db.get_client(client_id)
    if not client:
        raise ValueError(f"no client #{client_id}")
    as_of_date = _as_date(as_of) if as_of else date.today()
    projects = [dict(r) for r in db.conn.execute(
        "SELECT * FROM projects WHERE client_id = ? ORDER BY id",
        (client_id,)).fetchall()]
    invoices = []
    for r in db.conn.execute(
            """SELECT i.*, p.title AS project_title, p.late_fee_pct,
                      p.late_fee_grace_days
               FROM invoices i
               JOIN projects p ON p.id = i.project_id
               WHERE p.client_id = ?
               ORDER BY i.id""", (client_id,)).fetchall():
        inv = dict(r)
        inv["paid_cents"] = db.paid_cents(inv["id"])
        inv["outstanding_cents"] = (inv["amount_cents"]
                                    - inv["paid_cents"])
        inv["is_open"] = (inv["status"] in OPEN_INVOICE_STATUSES
                          and inv["outstanding_cents"] > 0)
        inv["days_overdue"] = None
        if inv["is_open"] and inv["due_date"]:
            inv["days_overdue"] = (as_of_date
                                   - _as_date(inv["due_date"])).days
        inv["fees_cents"] = (
            late_fee_summary(inv, as_of=as_of_date)["fees_cents"]
            if inv["is_open"] else 0)
        invoices.append(inv)
    currencies: dict[str, dict] = {}
    for inv in invoices:
        if inv["status"] in ("draft", "void"):
            continue
        row = currencies.setdefault(inv["currency"], {
            "currency": inv["currency"], "invoice_count": 0,
            "open_count": 0, "overdue_count": 0, "billed_cents": 0,
            "collected_cents": 0, "outstanding_cents": 0,
            "fees_cents": 0, "total_due_cents": 0})
        row["invoice_count"] += 1
        row["billed_cents"] += inv["amount_cents"]
        row["collected_cents"] += inv["paid_cents"]
        row["outstanding_cents"] += inv["outstanding_cents"]
        row["fees_cents"] += inv["fees_cents"]
        if inv["is_open"]:
            row["open_count"] += 1
            if inv["days_overdue"] is not None \
                    and inv["days_overdue"] > 0:
                row["overdue_count"] += 1
    for row in currencies.values():
        row["total_due_cents"] = (row["outstanding_cents"]
                                  + row["fees_cents"])
    return {
        "client": dict(client),
        "projects": projects,
        "invoices": invoices,
        "currencies": [currencies[c] for c in sorted(currencies)],
        "as_of": as_of_date.isoformat(),
    }


def project_summary(db: DB, project_id: int,
                    as_of: str | date | None = None) -> dict:
    """One project in full: terms, contract state, invoices, totals.

    The library read behind `project show` — the project-side mirror
    of `client_summary()` / `invoice show`. Returns the project row
    as a dict, its client, the latest signature record (status,
    signer, signed date, contract hash — never the signing token,
    signature image, or frozen contract text), every invoice on the
    project (id order, drafts and voids included so the operator
    sees them, each with the attributed freelancer's name,
    paid/outstanding from the payment ledger, and accrued late fees
    under contract §3), one totals row per currency, and
    ``unbilled_cents``: project value minus billable invoices billed
    in the project's own currency (negative when billed past the
    project value; other currencies never enter that subtraction).
    Totals count billable invoices only — drafts and voids are
    excluded, the same convention `client_summary()` uses;
    currencies are never mixed. Late fees accrue only on open
    invoices, projected to *as_of* (default today) through the same
    `late_fee_summary()` the `invoice late-fees` view uses, so the
    totals agree with it invoice by invoice. Raises ValueError for
    an unknown project or a bad *as_of* date. Read-only.
    """
    project = db.get_project(project_id)
    if not project:
        raise ValueError(f"no project #{project_id}")
    as_of_date = _as_date(as_of) if as_of else date.today()
    client = db.get_client(project["client_id"])
    sig = db.get_signature_for_project(project_id)
    signature = None
    if sig:
        signature = {k: sig.get(k) for k in
                     ("id", "project_id", "status", "signer_name",
                      "contract_hash", "signed_at", "created_at")}
    invoices = []
    for r in db.conn.execute(
            """SELECT i.*, p.title AS project_title, p.late_fee_pct,
                      p.late_fee_grace_days,
                      f.name AS freelancer_name
               FROM invoices i
               JOIN projects p ON p.id = i.project_id
               LEFT JOIN freelancers f ON f.id = i.freelancer_id
               WHERE i.project_id = ?
               ORDER BY i.id""", (project_id,)).fetchall():
        inv = dict(r)
        inv["paid_cents"] = db.paid_cents(inv["id"])
        inv["outstanding_cents"] = (inv["amount_cents"]
                                    - inv["paid_cents"])
        inv["is_open"] = (inv["status"] in OPEN_INVOICE_STATUSES
                          and inv["outstanding_cents"] > 0)
        inv["days_overdue"] = None
        if inv["is_open"] and inv["due_date"]:
            inv["days_overdue"] = (as_of_date
                                   - _as_date(inv["due_date"])).days
        inv["fees_cents"] = (
            late_fee_summary(inv, as_of=as_of_date)["fees_cents"]
            if inv["is_open"] else 0)
        invoices.append(inv)
    currencies: dict[str, dict] = {}
    for inv in invoices:
        if inv["status"] in ("draft", "void"):
            continue
        row = currencies.setdefault(inv["currency"], {
            "currency": inv["currency"], "invoice_count": 0,
            "open_count": 0, "overdue_count": 0, "billed_cents": 0,
            "collected_cents": 0, "outstanding_cents": 0,
            "fees_cents": 0, "total_due_cents": 0})
        row["invoice_count"] += 1
        row["billed_cents"] += inv["amount_cents"]
        row["collected_cents"] += inv["paid_cents"]
        row["outstanding_cents"] += inv["outstanding_cents"]
        row["fees_cents"] += inv["fees_cents"]
        if inv["is_open"]:
            row["open_count"] += 1
            if inv["days_overdue"] is not None \
                    and inv["days_overdue"] > 0:
                row["overdue_count"] += 1
    for row in currencies.values():
        row["total_due_cents"] = (row["outstanding_cents"]
                                  + row["fees_cents"])
    billed_own = currencies.get(project["currency"], {}).get(
        "billed_cents", 0)
    return {
        "project": dict(project),
        "client": dict(client) if client else None,
        "signature": signature,
        "invoices": invoices,
        "currencies": [currencies[c] for c in sorted(currencies)],
        "unbilled_cents": project["amount_cents"] - billed_own,
        "as_of": as_of_date.isoformat(),
    }


def payout_summary(db: DB, payout_id: int,
                   as_of: str | date | None = None) -> dict:
    """One payout in full: ledger position and freelancer balance.

    The library read behind `payout show` — the payout-side mirror of
    `client_summary()` / `project_summary()`. Returns the payout row
    as a dict, its freelancer, where this payout sits in that
    freelancer's ledger for its currency (chronological by paid date,
    then id: position, count, paid out before it, including it, and
    in total), the freelancer's per-currency earnings row for the
    payout's currency (billed / collected / outstanding / paid out /
    still owed, plus the split share fields when a split is set —
    the exact `freelancer_earnings()` numbers, currencies never
    mixed), and the payout timing for that currency from the exact
    `agency_summary()` row as of *as_of* (default today). A payout
    whose currency has no billable invoices left (e.g. the invoice
    was voided after payment) still resolves: earnings report zero
    billed/collected with the real paid-out total, and the timing
    status is None rather than a misleading phrase. Raises
    ValueError for an unknown payout or a bad *as_of* date.
    Read-only.
    """
    row = db.conn.execute(
        "SELECT * FROM payouts WHERE id = ?", (payout_id,)).fetchone()
    if not row:
        raise ValueError(f"no payout #{payout_id}")
    as_of_date = _as_date(as_of) if as_of else date.today()
    payout = dict(row)
    freelancer = db.get_freelancer(payout["freelancer_id"])
    currency = payout["currency"]
    ledger = [dict(r) for r in db.conn.execute(
        "SELECT * FROM payouts WHERE freelancer_id = ? "
        "AND currency = ? ORDER BY paid_at ASC, id ASC",
        (payout["freelancer_id"], currency)).fetchall()]
    position = next(i for i, p in enumerate(ledger, 1)
                    if p["id"] == payout_id)
    before = sum(p["amount_cents"] for p in ledger[:position - 1])
    total = sum(p["amount_cents"] for p in ledger)
    earnings = None
    for e in freelancer_earnings(db, payout["freelancer_id"]):
        if e["currency"] == currency:
            earnings = e
            break
    if earnings is None:
        split = freelancer["split_pct"] if freelancer else None
        earnings = {
            "freelancer_id": payout["freelancer_id"],
            "currency": currency, "split_pct": split,
            "invoice_count": 0, "invoiced_cents": 0,
            "collected_cents": 0, "outstanding_cents": 0,
            "paid_out_cents": total,
            "still_owed_cents": -total,
            "expected_payout_cents": (0 if split is not None
                                      else None),
            "still_due_to_freelancer_cents": (-total
                                              if split is not None
                                              else None),
        }
    timing = {"payout_status": None, "next_payout_date": None,
              "missed_payout_date": None, "suggested_cents": None}
    for r in agency_summary(db, payout["freelancer_id"],
                            as_of=as_of_date):
        if r["currency"] == currency:
            timing = {k: r.get(k) for k in timing}
            break
    return {
        "payout": payout,
        "freelancer": dict(freelancer) if freelancer else None,
        "ledger_position": position,
        "ledger_count": len(ledger),
        "paid_out_before_cents": before,
        "paid_out_including_cents": before + payout["amount_cents"],
        "paid_out_total_cents": total,
        "earnings": earnings,
        "timing": timing,
        "as_of": as_of_date.isoformat(),
    }


def payment_summary(db: DB, payment_id: int,
                    as_of: str | date | None = None) -> dict:
    """One payment in full: ledger position and invoice balance.

    The library read behind `payment show` — the money-in mirror of
    `payout_summary()`. Returns the payment row as a dict, its
    invoice joined with project + client + freelancer (the
    `DB.invoice_full()` dict, so amount / paid / outstanding agree
    with `invoice show`), where this payment sits in that invoice's
    ledger (chronological by paid date, then id: position, count,
    collected before it, including it, and in total, plus the
    outstanding balance before it and after it), how the paid date
    sits against the invoice due date (``days_vs_due``: positive =
    paid that many days late, negative = early, 0 = on the due
    date, None = no due date), accrued late fees on the current
    outstanding balance as of *as_of* (default today) through the
    same `late_fee_summary()` `invoice show` uses, and the
    attributed freelancer's payout timing for the invoice currency
    from the exact `agency_summary()` row (status None when the
    invoice is unassigned or its currency has no billable invoices
    left, e.g. voided after payment — the payment still resolves).
    Raises ValueError for an unknown payment or a bad *as_of* date.
    Read-only.
    """
    row = db.conn.execute(
        "SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if not row:
        raise ValueError(f"no payment #{payment_id}")
    as_of_date = _as_date(as_of) if as_of else date.today()
    payment = dict(row)
    invoice = db.invoice_full(payment["invoice_id"])
    ledger = invoice["payments"] if invoice else []
    position = next(i for i, p in enumerate(ledger, 1)
                    if p["id"] == payment_id)
    before = sum(p["amount_cents"] for p in ledger[:position - 1])
    total = sum(p["amount_cents"] for p in ledger)
    amount = invoice["amount_cents"] if invoice else 0
    days_vs_due = None
    if invoice and invoice["due_date"]:
        days_vs_due = (_as_date(payment["paid_at"])
                       - _as_date(invoice["due_date"])).days
    timing = {"payout_status": None, "next_payout_date": None,
              "missed_payout_date": None, "suggested_cents": None}
    if invoice and invoice["freelancer_id"] is not None:
        for r in agency_summary(db, invoice["freelancer_id"],
                                as_of=as_of_date):
            if r["currency"] == invoice["currency"]:
                timing = {k: r.get(k) for k in timing}
                break
    return {
        "payment": payment,
        "invoice": invoice,
        "ledger_position": position,
        "ledger_count": len(ledger),
        "collected_before_cents": before,
        "collected_including_cents": before + payment["amount_cents"],
        "collected_total_cents": total,
        "outstanding_before_cents": amount - before,
        "outstanding_after_cents": (amount - before
                                    - payment["amount_cents"]),
        "days_vs_due": days_vs_due,
        "late_fees": (late_fee_summary(invoice, as_of=as_of_date)
                      if invoice else None),
        "timing": timing,
        "as_of": as_of_date.isoformat(),
    }


def payment_list(db: DB, invoice_id: int | None = None,
                 client_id: int | None = None,
                 freelancer_id: int | None = None,
                 currency: str | None = None,
                 method: str | None = None,
                 as_of: str | date | None = None) -> list[dict]:
    """The payment ledger, newest first — money in, whole book.

    The library read behind `payment list`, the money-in mirror of
    `db.list_payouts()` behind `payout list`: every recorded
    payment (including payments against invoices now paid in full
    or voided after payment, so the ledger reconciles), joined
    with its invoice, project, client, and attributed freelancer.
    Optional *invoice_id* / *client_id* / *freelancer_id* /
    *currency* (case-insensitive invoice currency code) / *method*
    (exact method text, case-insensitive — a payment with no method
    recorded never matches; a blank currency or method is no
    restriction) filters restrict the ledger and combine (AND); an
    unknown id raises ValueError rather than silently listing
    nothing.

    Each assigned row also carries the attributed freelancer's
    payout timing for the payment's own currency — *payout_status*
    (due / overdue / upcoming / settled / no schedule),
    *next_payout_date*, and *missed_payout_date* — taken from the
    exact `agency_summary()` rows `payment show` uses, projected
    to *as_of* (default today), so the ledger answers "money came
    in; does the freelancer need paying now" without
    cross-checking `payout due` / `overdue`. Unassigned rows and
    currencies with no billable invoices left (e.g. voided after
    payment) carry None timing rather than a misleading status.
    Raises ValueError for a bad *as_of* date. Read-only.
    """
    if invoice_id is not None and not db.get_invoice(invoice_id):
        raise ValueError(f"no invoice #{invoice_id}")
    if client_id is not None and not db.get_client(client_id):
        raise ValueError(f"no client #{client_id}")
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        raise ValueError(f"no freelancer #{freelancer_id}")
    as_of_date = _as_date(as_of) if as_of else date.today()
    timing = {(r["freelancer_id"], r["currency"]): r
              for r in agency_summary(db, freelancer_id,
                                      as_of=as_of_date)
              if r["currency"]}
    rows = db.list_payments(invoice_id=invoice_id,
                            client_id=client_id,
                            freelancer_id=freelancer_id,
                            currency=currency, method=method)
    for row in rows:
        t = timing.get((row["freelancer_id"], row["currency"]), {})
        row["payout_status"] = t.get("payout_status")
        row["next_payout_date"] = t.get("next_payout_date")
        row["missed_payout_date"] = t.get("missed_payout_date")
    return rows


PAYMENT_LIST_CSV_COLUMNS = [
    "payment_id", "invoice_id", "invoice_kind", "invoice_status",
    "client", "project", "freelancer", "paid_at", "method",
    "amount", "currency", "note", "payout_status", "payout_date",
]


def payment_list_csv(rows: list[dict]) -> str:
    """The `payment list` ledger as CSV — one row per payment.

    *rows* are `payment_list()` dicts, newest first, so a filtered
    list exports exactly the rows it printed (unlike the
    whole-ledger `payments_csv()` behind `invoice report`).
    Columns mirror the text lines plus the invoice kind/status and
    the attributed freelancer (empty when unassigned); the timing
    columns carry the same per-currency status the text appends,
    with *payout_date* the missed run date when overdue, the next
    payout date when due or upcoming, and empty for settled / no
    schedule / unassigned. Free-text cells (client, project,
    freelancer, method, note) are neutralized against CSV formula
    injection (see `_csv_cell`). An empty ledger exports a
    header-only CSV. Read-only.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(PAYMENT_LIST_CSV_COLUMNS)
    for p in rows:
        status = p.get("payout_status") or ""
        payout_date = _payout_date_for(status, p)
        w.writerow([_csv_cell(v) for v in [
            p["id"], p["invoice_id"], p["invoice_kind"],
            p["invoice_status"], p["client_name"],
            p["project_title"], p["freelancer_name"] or "",
            p["paid_at"], p["method"] or "",
            _units(p["amount_cents"]), p["currency"],
            p["note"] or "", status, payout_date,
        ]])
    return buf.getvalue()
