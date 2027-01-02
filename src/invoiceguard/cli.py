"""invoiceguard CLI — freelancer payment enforcement."""

from __future__ import annotations

import shutil
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

import click

from . import __version__
from .config import (CONFIG_TEMPLATE, config_path, db_path, load_config,
                     templates_dir)
from .contracts import render_contract
from .db import DB, pct_of_cents, resolve_dunning_policy
from .dunning import STAGES, check_due, money
from .late_fees import late_fee_summary
from .messaging import (message_channel, messaging_configured,
                        messaging_from_config, normalize_phone,
                        render_message, send_message)
from .reports import (agency_summary, agency_summary_csv,
                      agency_summary_totals, check_due_csv,
                      client_list_csv, client_summary,
                      freelancer_earnings,
                      freelancer_list_csv, freelancer_show_csv,
                      freelancer_show_invoices_csv,
                      freelancer_show_payouts_csv,
                      invoice_list_csv,
                      invoice_report_summary_csv,
                      invoices_csv, late_fees_csv, next_payout_date,
                      notify_csv, payment_list, payment_list_csv,
                      payment_summary, payments_csv,
                      pay_run_csv, payout_due, payout_overdue,
                      payout_record_csv, payout_schedule,
                      payout_summary,
                      payout_schedule_csv,
                      payout_schedule_timing,
                      payout_suggestion_timing, payout_suggestions,
                      payout_suggestions_csv, payouts_csv,
                      project_list_csv, project_sign_status_csv,
                      project_summary,
                      receivables_report, recorded_payment_csv,
                      settle_payouts_csv)
from .stripe_links import create_payment_link, default_due_date

TEMPLATE_SOURCE = Path(__file__).resolve().parent / "email_templates"


def _amount_to_cents(raw: str) -> int:
    """Parse a user-typed money amount ("250", "19.99") into exact cents.

    Decimal parsing rounded half-up — the project's money convention
    (see late_fees.py). Float + Python's round() (banker's rounding on
    a binary approximation) silently turned e.g. 1.005 into 100 cents
    instead of 101. Raises ClickException on garbage or non-positive
    input, before anything is written.
    """
    try:
        cents = (Decimal(str(raw).strip()) * 100).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise click.ClickException(
            f"invalid amount {raw!r} — use a plain number like 250 "
            f"or 19.99")
    if cents <= 0:
        raise click.ClickException("amount must be positive")
    return int(cents)


def _validate_percent(name: str, value: float) -> float:
    """Validate a user-typed percentage (0–100 inclusive).

    `project create` writes --deposit-pct / --late-fee-pct into the stored
    project AND into the generated contract text, so an out-of-range value
    (e.g. a 500% deposit, or a negative late-fee rate) would silently
    produce nonsense money math and a nonsense legal clause. Raises
    ClickException on anything outside [0, 100], before anything is
    written.
    """
    if not 0 <= value <= 100:
        raise click.ClickException(
            f"{name} must be between 0 and 100 (got {value})")
    return value


def _db() -> DB:
    return DB(db_path())


def _csv_stdout(csv_path: str, csv_text: str) -> bool:
    """Handle a `--csv` path: print the CSV when PATH is "-".

    Returns True when the caller should return immediately (stdout
    mode: the CSV replaces the text lines); a file path is written
    and returns False, so the caller still prints its text lines
    and the `wrote ... CSV` note at the end.
    """
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return True
    Path(csv_path).write_text(csv_text, encoding="utf-8")
    return False


def _recorded_payment_csv_text(db, inv, res) -> str:
    """The `--csv` row for a just-recorded payment.

    *inv* is the invoice row from before the payment, *res* the
    dict `DB.record_payment()` returned. The payment row itself is
    the newest ledger row (highest id — the one just inserted, even
    if an older row carries a later `paid_at`).
    """
    payment = max(db.payments(inv["id"]), key=lambda p: p["id"])
    project = db.get_project(inv["project_id"])
    client = db.get_client(project["client_id"]) if project else None
    return recorded_payment_csv(
        payment, client["name"] if client else "", inv["currency"],
        status=res["status"],
        outstanding_cents=res["outstanding_cents"])


@click.group()
@click.version_option(__version__)
def cli():
    """InvoiceGuard — deposit links + contract, then automated collections."""


# -- init ----------------------------------------------------------------
@cli.command()
def init():
    """Create ~/.invoiceguard (config template, DB, email templates)."""
    cfg_path = config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    if not cfg_path.exists():
        cfg_path.write_text(CONFIG_TEMPLATE, encoding="utf-8")
        click.echo(f"wrote config template: {cfg_path}")
    else:
        click.echo(f"config already exists: {cfg_path}")

    db = DB(db_path())  # creates tables
    db.close()
    click.echo(f"database ready: {db_path()}")

    tdir = templates_dir()
    tdir.mkdir(parents=True, exist_ok=True)
    for src in TEMPLATE_SOURCE.glob("*.md"):
        dest = tdir / src.name
        if not dest.exists():
            shutil.copy(src, dest)
            click.echo(f"installed template: {dest}")
    click.echo("done. Edit the config, then add a Stripe test key.")


# -- client ---------------------------------------------------------------
@cli.group()
def client():
    """Manage clients."""


@client.command("add")
@click.option("--name", required=True, help="Client name")
@click.option("--email", default=None, help="Client email (for dunning)")
@click.option("--phone", default=None,
              help="Client phone in E.164 form, e.g. +15551234567 "
                   "(for SMS/WhatsApp escalation)")
def client_add(name, email, phone):
    """Add a client."""
    if phone and not normalize_phone(phone):
        raise click.ClickException(
            f"invalid phone number {phone!r} — use E.164 form, "
            f"e.g. +15551234567")
    db = _db()
    cid = db.add_client(name, email, normalize_phone(phone) if phone else None)
    db.close()
    click.echo(f"client #{cid}: {name} <{email or 'no email'}>"
               + (f" phone {normalize_phone(phone)}" if phone else ""))


@client.command("set-email")
@click.argument("client_id", type=int)
@click.option("--email", default=None,
              help="Email address (for dunning); omit (or pass empty) "
                   "to clear it")
def client_set_email(client_id, email):
    """Set or clear a client's email address (dunning)."""
    db = _db()
    if not db.get_client(client_id):
        db.close()
        raise click.ClickException(f"no client #{client_id}")
    normalized = email.strip() if email and email.strip() else None
    db.set_client_email(client_id, normalized)
    db.close()
    click.echo(f"client #{client_id}: email "
               f"{normalized or '(cleared)'}")


@client.command("set-phone")
@click.argument("client_id", type=int)
@click.option("--phone", default=None,
              help="Phone in E.164 form; omit (or pass empty) to clear it")
def client_set_phone(client_id, phone):
    """Set or clear a client's phone number (SMS/WhatsApp escalation)."""
    db = _db()
    if not db.get_client(client_id):
        db.close()
        raise click.ClickException(f"no client #{client_id}")
    normalized = normalize_phone(phone) if phone else None
    if phone and not normalized:
        db.close()
        raise click.ClickException(
            f"invalid phone number {phone!r} — use E.164 form, "
            f"e.g. +15551234567")
    db.set_client_phone(client_id, normalized)
    db.close()
    click.echo(f"client #{client_id}: phone "
               f"{normalized or '(cleared)'}")


def _format_policy(policy: dict) -> str:
    return ", ".join(
        f"{s}={'off' if policy[s] is None else policy[s]}"
        for s in STAGES)


@client.command("set-dunning-policy")
@click.argument("client_id", type=int)
@click.option("--day1", type=int, default=None,
              help="Days overdue before the polite nudge fires "
                   "(0 disables the stage)")
@click.option("--day7", type=int, default=None,
              help="Days overdue before the firm reminder fires "
                   "(0 disables the stage)")
@click.option("--day15", type=int, default=None,
              help="Days overdue before the formal notice fires "
                   "(0 disables the stage)")
@click.option("--reset", is_flag=True,
              help="Clear custom thresholds back to the global defaults")
def client_set_dunning_policy(client_id, day1, day7, day15, reset):
    """Set a client's dunning stage thresholds (agency mode).

    Each --dayN takes the days-overdue threshold for that stage; 0
    disables the stage for this client; omit a flag to leave it unchanged.
    Thresholds must keep escalation order (day1 -> day7 -> day15).
    """
    db = _db()
    if not db.get_client(client_id):
        db.close()
        raise click.ClickException(f"no client #{client_id}")
    if reset:
        if any(v is not None for v in (day1, day7, day15)):
            db.close()
            raise click.ClickException(
                "--reset cannot be combined with --day1/--day7/--day15")
        policy = db.reset_client_dunning_policy(client_id)
    else:
        if all(v is None for v in (day1, day7, day15)):
            db.close()
            raise click.ClickException(
                "nothing to change — pass --day1, --day7, --day15, or --reset")
        try:
            policy = db.set_client_dunning_policy(
                client_id, day1=day1, day7=day7, day15=day15)
        except ValueError as e:
            db.close()
            raise click.ClickException(str(e))
    db.close()
    click.echo(f"client #{client_id}: dunning policy "
               f"{_format_policy(policy)}")


@client.command("list")
@click.option("--has-email/--no-email", "has_email", default=None,
              help="Only show clients with an email address "
                   "(--has-email) or without one (--no-email; "
                   "dunning skips those)")
@click.option("--custom-dunning/--default-dunning",
              "custom_dunning", default=None,
              help="Only show clients with a per-client dunning "
                   "override (--custom-dunning) or on the global "
                   "defaults throughout (--default-dunning)")
@click.option("--has-phone/--no-phone", "has_phone", default=None,
              help="Only show clients with a phone number "
                   "(--has-phone) or without one (--no-phone; "
                   "SMS/WhatsApp notify cannot reach those)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the list as CSV to PATH "
                   "('-' prints the CSV instead of the text list)")
def client_list(has_email, custom_dunning, has_phone, csv_path):
    """List clients.

    `--has-email` / `--no-email`, `--custom-dunning` /
    `--default-dunning` and `--has-phone` / `--no-phone` restrict
    the list and combine (AND); an empty result prints
    `no clients found` instead of silence.

    The `--csv` export writes exactly the listed rows as a
    spreadsheet: one row per client, in the same id order the text
    lines print them, with the same columns the text lines print
    (client id, name, email, phone, and the per-client
    dunning-policy overrides from the `[dunning ...]` marker). An
    empty list exports a header-only CSV. Read-only.
    """
    db = _db()
    rows = db.list_clients(has_email=has_email,
                           custom_dunning=custom_dunning,
                           has_phone=has_phone)
    csv_text = client_list_csv(rows) if csv_path else None
    db.close()
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    if not rows:
        click.echo("no clients found")
    for r in rows:
        policy = resolve_dunning_policy(r)
        overrides = [
            f"{s}={'off' if policy[s] is None else policy[s]}"
            for s in STAGES
            if r["dunning_" + s] is not None
        ]
        marker = f"  [dunning {' '.join(overrides)}]" if overrides else ""
        click.echo(f"#{r['id']:>3}  {r['name']:<30} {r['email'] or '':<28} "
                   f"{r['phone'] or ''}{marker}")
    if csv_path:
        click.echo(f"wrote client list CSV: {csv_path} "
                   f"({len(rows)} rows)")


@client.command("show")
@click.argument("client_id", type=int)
@click.option("--as-of", "as_of", default=None,
              help="Project days overdue and late fees as of "
                   "YYYY-MM-DD (default: today)")
def client_show(client_id, as_of):
    """Show one client in full, without opening the dashboard.

    Contact details (email/phone, printed as `(none)` when unset —
    an email-less client is skipped by dunning, so the gap is shown,
    not hidden), the effective dunning policy with any per-client
    overrides named, per-currency billed / collected / outstanding
    totals with accrued late fees and total due (billable invoices
    only — drafts and voids excluded, currencies never mixed), then
    the client's projects and every invoice on them. `--as-of`
    projects the days-overdue and late-fee figures to that day; an
    invalid date and an unknown client are clean errors. Read-only.
    """
    if as_of:
        try:
            date.fromisoformat(as_of[:10])
        except ValueError:
            raise click.ClickException(
                f"bad --as-of date {as_of!r} \u2014 use YYYY-MM-DD")
    db = _db()
    try:
        summary = client_summary(db, client_id, as_of=as_of)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    db.close()
    c = summary["client"]
    click.echo(f"client #{c['id']}: {c['name']}")
    click.echo(f"  email:   {c['email'] or '(none)'}")
    click.echo(f"  phone:   {c['phone'] or '(none)'}")
    policy = resolve_dunning_policy(c)
    overrides = [s for s in STAGES if c["dunning_" + s] is not None]
    marker = ("custom: " + ", ".join(overrides) if overrides
              else "global defaults")
    click.echo(f"  dunning: {_format_policy(policy)} ({marker})")
    if summary["currencies"]:
        for r in summary["currencies"]:
            cur = r["currency"]
            click.echo(
                f"  {cur}: billed {money(r['billed_cents'], cur)}, "
                f"collected {money(r['collected_cents'], cur)}, "
                f"outstanding {money(r['outstanding_cents'], cur)} "
                f"({r['invoice_count']} invoice"
                f"{'s' if r['invoice_count'] != 1 else ''}, "
                f"{r['open_count']} open, "
                f"{r['overdue_count']} overdue), "
                f"late fees {money(r['fees_cents'], cur)} accrued "
                f"as of {summary['as_of']}, "
                f"total due {money(r['total_due_cents'], cur)}")
    else:
        click.echo("  (no billable invoices)")
    click.echo("  projects:")
    if summary["projects"]:
        for proj in summary["projects"]:
            ack = ("contract acknowledged" if proj["contract_ack"]
                   else "contract not acknowledged")
            click.echo(f"    #{proj['id']} {proj['title']} \u2014 "
                       f"{money(proj['amount_cents'], proj['currency'])}"
                       f", {ack}")
    else:
        click.echo("    none")
    click.echo("  invoices:")
    if summary["invoices"]:
        for inv in summary["invoices"]:
            cur = inv["currency"]
            line = (f"    #{inv['id']} {inv['kind']} {inv['status']} "
                    f"{money(inv['amount_cents'], cur)} "
                    f"collected {money(inv['paid_cents'], cur)} "
                    f"outstanding "
                    f"{money(inv['outstanding_cents'], cur)} "
                    f"due {inv['due_date'][:10] if inv['due_date'] else '-'}")
            if inv["days_overdue"] is not None \
                    and inv["days_overdue"] > 0:
                d = inv["days_overdue"]
                line += f" ({d} day{'s' if d != 1 else ''} overdue)"
            line += f"  {inv['project_title']}"
            click.echo(line)
    else:
        click.echo("    none")


# -- freelancer (agency mode) -------------------------------------------
@cli.group()
def freelancer():
    """Manage freelancers (agency roster)."""


def _fmt_split(pct: float) -> str:
    """Render a split percentage without a dangling .0 (70, not 70.0)."""
    return f"{pct:g}%"


@freelancer.command("add")
@click.option("--name", required=True, help="Freelancer name")
@click.option("--email", default=None, help="Freelancer email")
@click.option("--phone", default=None,
              help="Freelancer phone in E.164 form, e.g. +15551234567")
@click.option("--split-pct", "split_pct", type=float, default=None,
              help="Revenue-split percentage of collected earnings "
                   "(0-100); omit for no split")
def freelancer_add(name, email, phone, split_pct):
    """Add a freelancer to the agency roster."""
    if phone and not normalize_phone(phone):
        raise click.ClickException(
            f"invalid phone number {phone!r} — use E.164 form, "
            f"e.g. +15551234567")
    if split_pct is not None:
        _validate_percent("--split-pct", split_pct)
    db = _db()
    try:
        fid = db.add_freelancer(
            name, email, normalize_phone(phone) if phone else None,
            split_pct=split_pct)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    db.close()
    click.echo(f"freelancer #{fid}: {name} <{email or 'no email'}>"
               + (f" phone {normalize_phone(phone)}" if phone else "")
               + (f" split {_fmt_split(split_pct)}"
                  if split_pct is not None else ""))


@freelancer.command("set-email")
@click.argument("freelancer_id", type=int)
@click.option("--email", default=None,
              help="Email address; omit (or pass empty) to clear it")
def freelancer_set_email(freelancer_id, email):
    """Set or clear a freelancer's email address."""
    db = _db()
    if not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    normalized = email.strip() if email and email.strip() else None
    db.set_freelancer_email(freelancer_id, normalized)
    db.close()
    click.echo(f"freelancer #{freelancer_id}: email "
               f"{normalized or '(cleared)'}")


@freelancer.command("set-phone")
@click.argument("freelancer_id", type=int)
@click.option("--phone", default=None,
              help="Phone in E.164 form; omit (or pass empty) to clear it")
def freelancer_set_phone(freelancer_id, phone):
    """Set or clear a freelancer's phone number."""
    db = _db()
    if not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    normalized = normalize_phone(phone) if phone else None
    if phone and not normalized:
        db.close()
        raise click.ClickException(
            f"invalid phone number {phone!r} — use E.164 form, "
            f"e.g. +15551234567")
    db.set_freelancer_phone(freelancer_id, normalized)
    db.close()
    click.echo(f"freelancer #{freelancer_id}: phone "
               f"{normalized or '(cleared)'}")


@freelancer.command("set-split")
@click.argument("freelancer_id", type=int)
@click.option("--split-pct", "split_pct", type=float, required=True,
              help="Revenue-split percentage of collected earnings "
                   "(0-100)")
def freelancer_set_split(freelancer_id, split_pct):
    """Set a freelancer's revenue-split percentage of collected earnings.

    The split feeds `freelancer show`: each currency line reports the
    freelancer's expected share of what was collected and what is still
    due to them after recorded payouts. Bookkeeping only — it does not
    change the payout guard, which still refuses money the agency has
    not collected.
    """
    _validate_percent("--split-pct", split_pct)
    db = _db()
    try:
        db.set_freelancer_split(freelancer_id, split_pct)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    db.close()
    click.echo(f"freelancer #{freelancer_id}: split "
               f"{_fmt_split(split_pct)}")


def _fmt_schedule(cadence: str | None, day: int | None) -> str:
    """Render a payout schedule: 'monthly on day 15', 'weekly on Friday'."""
    if cadence is None:
        return "no schedule set"
    if cadence == "weekly":
        weekday = ["Monday", "Tuesday", "Wednesday", "Thursday",
                   "Friday", "Saturday", "Sunday"][day - 1]
        return f"weekly on {weekday}"
    return f"monthly on day {day}"


@freelancer.command("set-schedule")
@click.argument("freelancer_id", type=int)
@click.option("--cadence", type=click.Choice(["weekly", "monthly"]),
              required=True,
              help="How often payouts recur: weekly or monthly")
@click.option("--day", type=int, required=True,
              help="Weekly: ISO weekday 1-7 (Monday-Sunday); "
                   "monthly: day of month 1-31")
def freelancer_set_schedule(freelancer_id, cadence, day):
    """Set a freelancer's payout schedule.

    The schedule feeds `freelancer show` and `payout schedule`, which
    derive the next payout date from it. Bookkeeping only — a schedule
    never records or transfers a payout; `payout settle` still records
    the actual payouts.
    """
    db = _db()
    try:
        db.set_freelancer_schedule(freelancer_id, cadence, day)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    db.close()
    click.echo(f"freelancer #{freelancer_id}: schedule "
               f"{_fmt_schedule(cadence, day)}")


@freelancer.command("clear-schedule")
@click.argument("freelancer_id", type=int)
def freelancer_clear_schedule(freelancer_id):
    """Clear a freelancer's payout schedule."""
    db = _db()
    try:
        db.set_freelancer_schedule(freelancer_id, None, None)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    db.close()
    click.echo(f"freelancer #{freelancer_id}: schedule (cleared)")


@freelancer.command("list")
@click.option("--has-email/--no-email", "has_email", default=None,
              help="Only show freelancers with an email address "
                   "(--has-email) or without one (--no-email)")
@click.option("--has-schedule/--no-schedule", "has_schedule",
              default=None,
              help="Only show freelancers with a payout schedule "
                   "(--has-schedule) or without one "
                   "(--no-schedule; those never appear in a "
                   "pay run)")
@click.option("--has-phone/--no-phone", "has_phone", default=None,
              help="Only show freelancers with a phone number "
                   "(--has-phone) or without one (--no-phone)")
@click.option("--has-split/--no-split", "has_split", default=None,
              help="Only show freelancers with a revenue split "
                   "set (--has-split; a 0% split counts) or "
                   "without one (--no-split; payout settle "
                   "skips those)")
@click.option("--as-of", "as_of", default=None,
              help="Project payout timing as of YYYY-MM-DD "
                   "(default: today)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the roster as CSV to PATH "
                   "('-' prints the CSV instead of the text list)")
def freelancer_list(has_email, has_schedule, has_phone, has_split,
                    as_of, csv_path):
    """List freelancers.

    `--has-email` / `--no-email`, `--has-schedule` /
    `--no-schedule`, `--has-phone` / `--no-phone` and
    `--has-split` / `--no-split` (a 0% split counts as set;
    no split means `payout settle` skips that freelancer)
    restrict the roster and combine (AND); a
    filtered result with nobody in it prints
    `no freelancers found` instead of silence (an unfiltered
    empty roster still prints nothing, as before).

    Each line also carries payout timing, taken from the same
    `agency summary` rows (derived from the exact `payout due` /
    `overdue` rules as of `--as-of`, default today): due, overdue
    (with the missed run date), upcoming, settled, or no schedule —
    rolled up across the freelancer's currencies with the same
    overdue-beats-due-beats-upcoming precedence `payout schedule`
    uses, so the roster itself answers "does this freelancer need
    paying now" without cross-checking `payout due` and
    `payout overdue`. Freelancers with no billable invoices carry
    no timing phrase. An invalid `--as-of` is a clean error, not a
    traceback. The `--csv` export writes exactly the listed rows
    as a spreadsheet: one row per freelancer with the same columns the
    text lines print (freelancer, email, phone, split) plus the same
    timing in trailing `payout_status` / `payout_date` columns. An
    empty roster exports a header-only CSV. Read-only.
    """
    db = _db()
    rows = db.list_freelancers(has_email=has_email,
                               has_schedule=has_schedule,
                               has_phone=has_phone,
                               has_split=has_split)
    try:
        timing = payout_schedule_timing(db, as_of=as_of)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    csv_text = freelancer_list_csv(rows, timing) if csv_path else None
    db.close()
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    if not rows and (has_email is not None
                     or has_schedule is not None
                     or has_phone is not None
                     or has_split is not None):
        click.echo("no freelancers found")
    for r in rows:
        split = f" {_fmt_split(r['split_pct'])}" \
            if r["split_pct"] is not None else ""
        t = timing.get(r["id"], {})
        status = t.get("payout_status")
        count = t.get("payout_currencies") or 0
        many = f" ({count} currencies, " if count > 1 else " ("
        if status == "overdue":
            timing_txt = (f"  payout overdue"
                          f"{many}missed {t['missed_payout_date']})")
        elif status == "due":
            timing_txt = (f"  payout due"
                          f"{many}next payout {t['next_payout_date']})")
        elif status == "upcoming":
            timing_txt = (f"  payout upcoming"
                          f"{many}next payout {t['next_payout_date']})")
        elif status == "settled":
            timing_txt = "  payout settled"
        elif status == "no schedule":
            timing_txt = "  payout no schedule"
        else:
            timing_txt = ""
        click.echo(f"#{r['id']:>3}  {r['name']:<30} {r['email'] or '':<28} "
                   f"{r['phone'] or ''}{split}" + timing_txt)
    if csv_path:
        click.echo(f"wrote freelancer list CSV: {csv_path} "
                   f"({len(rows)} rows)")


@freelancer.command("show")
@click.argument("freelancer_id", type=int)
@click.option("--as-of", "as_of", default=None,
              help="Project payout timing as of YYYY-MM-DD "
                   "(default: today)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the earnings detail as CSV to PATH "
                   "('-' prints the CSV instead of the text view)")
@click.option("--invoices-csv", "invoices_csv_path", default=None,
              metavar="PATH",
              help="Also write the attributed invoice lines as CSV "
                   "to PATH ('-' prints it instead of the text view)")
@click.option("--payouts-csv", "payouts_csv_path", default=None,
              metavar="PATH",
              help="Also write the recorded payouts as CSV "
                   "to PATH ('-' prints it instead of the text view)")
def freelancer_show(freelancer_id, as_of, csv_path, invoices_csv_path,
                    payouts_csv_path):
    """Show a freelancer: contact details, earnings, payouts, invoices.

    Earnings are per currency: billed (attributed invoices in a real
    state — drafts and voids excluded), collected (payment ledger),
    outstanding — plus paid out and still owed from the payout ledger.
    When a revenue split is set (`--split-pct` / `freelancer set-split`),
    each currency line also shows the freelancer's expected share of
    what was collected and what is still due to them after payouts.
    Each currency line also carries payout timing, taken from the same
    `agency summary` rows (derived from the exact `payout due` /
    `overdue` rules as of `--as-of`, default today): due, overdue
    (with the missed run date), upcoming, settled, or no schedule — so
    drilling into one freelancer answers "does this freelancer need
    paying now" without cross-checking `payout due` and
    `payout overdue`. The `schedule:` line's next payout date is
    projected to `--as-of` as well. The attributed invoice lines and the recorded
    payouts follow. The `--csv` export writes the earnings detail as
    a spreadsheet: one row per currency with the same contact,
    schedule, and money columns the text lines print, plus the same
    timing in trailing `payout_status` / `payout_date` columns. The
    `--invoices-csv` export writes the attributed invoice lines as a
    spreadsheet: one row per invoice, in the same id order the text
    lines print them, with the same columns the text lines print
    (invoice id, client, currency, amount, collected, outstanding,
    status) plus the same timing in trailing `payout_status` /
    `payout_date` columns. The `--payouts-csv` export writes the
    recorded payouts as a spreadsheet: one row per payout, in the
    same newest-first order the text lines print them, with the same
    columns the text lines print (payout id, currency, amount, paid
    date, method, note) plus the same timing in trailing
    `payout_status` / `payout_date` columns. Read-only.
    """
    if sum(p == "-" for p in
           (csv_path, invoices_csv_path, payouts_csv_path)) > 1:
        raise click.ClickException(
            "only one CSV can be printed to stdout — "
            "give the others a file path")
    db = _db()
    try:
        rows = freelancer_earnings(db, freelancer_id)
        timing = {r["currency"]: r for r in
                  agency_summary(db, freelancer_id, as_of=as_of)}
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    f = db.get_freelancer(freelancer_id)
    csv_text = freelancer_show_csv(f, rows, timing) if csv_path else None
    attributed = [dict(r) for r in db.list_invoices()
                  if r["freelancer_id"] == freelancer_id
                  and r["status"] not in ("draft", "void")]
    for inv in attributed:
        inv["paid_cents"] = db.paid_cents(inv["id"])
        inv["outstanding_cents"] = (inv["amount_cents"]
                                   - inv["paid_cents"])
    payouts = db.list_payouts(freelancer_id)
    db.close()
    inv_csv = (freelancer_show_invoices_csv(f, attributed, timing)
               if invoices_csv_path else None)
    pay_csv = (freelancer_show_payouts_csv(f, payouts, timing)
               if payouts_csv_path else None)

    notes = []
    stdout_csv = None
    if csv_path == "-":
        stdout_csv = csv_text
    elif csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
        notes.append(f"wrote freelancer show CSV: {csv_path} "
                     f"({len(rows)} rows)")
    if invoices_csv_path == "-":
        stdout_csv = inv_csv
    elif invoices_csv_path:
        Path(invoices_csv_path).write_text(inv_csv, encoding="utf-8")
        notes.append(f"wrote freelancer show invoices CSV: "
                     f"{invoices_csv_path} ({len(attributed)} rows)")
    if payouts_csv_path == "-":
        stdout_csv = pay_csv
    elif payouts_csv_path:
        Path(payouts_csv_path).write_text(pay_csv, encoding="utf-8")
        notes.append(f"wrote freelancer show payouts CSV: "
                     f"{payouts_csv_path} ({len(payouts)} rows)")
    if stdout_csv is not None:
        for n in notes:
            click.echo(n, err=True)
        click.echo(stdout_csv, nl=False)
        return

    def _money(cents):
        return f"{cents / 100:,.2f}"

    click.echo(f"freelancer #{f['id']}: {f['name']}")
    if f["email"]:
        click.echo(f"  email: {f['email']}")
    if f["phone"]:
        click.echo(f"  phone: {f['phone']}")
    if f["split_pct"] is not None:
        click.echo(f"  split: {_fmt_split(f['split_pct'])} of collected "
                   f"earnings")
    if f["payout_cadence"] is not None:
        # Projected with --as-of like the timing lines below: the
        # header used to compute the next payout date as of today even
        # with --as-of, so it disagreed with the timing on the same
        # screen (as of 2026-10-10 it said "next payout 2026-11-15"
        # while the timing line said "payout overdue (missed
        # 2026-09-15)").
        nxt = next_payout_date(f["payout_cadence"], f["payout_day"],
                               as_of=as_of)
        sched = _fmt_schedule(f["payout_cadence"], f["payout_day"])
        nxt_txt = nxt.isoformat() if nxt else "none"
        click.echo(f"  schedule: {sched} (next payout {nxt_txt})")
    for r in rows:
        cur = r["currency"] or "(no billable invoices)"
        share = ""
        if r["currency"] and r["expected_payout_cents"] is not None:
            share = (f", share ({_fmt_split(r['split_pct'])}): "
                     f"{_money(r['expected_payout_cents'])}, still due "
                     f"to freelancer: "
                     f"{_money(r['still_due_to_freelancer_cents'])}")
        timing_txt = ""
        if r["currency"]:
            t = timing.get(r["currency"], {})
            status = t.get("payout_status")
            if status == "overdue":
                timing_txt = (f", payout overdue "
                              f"(missed {t['missed_payout_date']})")
            elif status == "due":
                timing_txt = (f", payout due "
                              f"(next payout {t['next_payout_date']})")
            elif status == "upcoming":
                timing_txt = (f", payout upcoming "
                              f"(next payout {t['next_payout_date']})")
            elif status == "settled":
                timing_txt = ", payout settled"
            elif status == "no schedule":
                timing_txt = ", payout no schedule"
        click.echo(f"  {cur}: billed {_money(r['invoiced_cents'])}, "
                   f"collected {_money(r['collected_cents'])}, "
                   f"outstanding {_money(r['outstanding_cents'])} "
                   f"({r['invoice_count']} invoices)"
                   + (f", paid out {_money(r['paid_out_cents'])}, "
                      f"still owed {_money(r['still_owed_cents'])}"
                      if r["currency"] else "")
                   + share + timing_txt)
    if attributed:
        click.echo("  invoices:")
        for inv in sorted(attributed, key=lambda i: i["id"]):
            click.echo(
                f"    #{inv['id']:<4} {inv['client_name']:<22} "
                f"{inv['currency']} {_money(inv['amount_cents']):>12}  "
                f"collected {_money(inv['paid_cents']):>12}  "
                f"outstanding {_money(inv['outstanding_cents']):>12}  "
                f"{inv['status']}")
    if payouts:
        click.echo("  payouts:")
        for p in payouts:
            detail = f"{p['currency']} {_money(p['amount_cents']):>12}  " \
                     f"{p['paid_at'][:10]}"
            if p["method"]:
                detail += f"  {p['method']}"
            if p["note"]:
                detail += f"  \"{p['note']}\""
            click.echo(f"    #{p['id']:<4} {detail}")
    for n in notes:
        click.echo(n)


# -- payout (agency mode) ----------------------------------------------
@cli.group()
def payout():
    """Record and list payouts to freelancers (agency roster)."""


@payout.command("record")
@click.option("--freelancer", "freelancer_id", type=int, required=True,
              help="Freelancer id (see `freelancer list`)")
@click.option("--amount", required=True,
              help="Amount in currency units, e.g. 250.50")
@click.option("--currency", default="USD",
              help="Currency code; matched against the freelancer's "
                   "collected invoices")
@click.option("--paid-at", "paid_at", default=None,
              help="Payout date YYYY-MM-DD (default: now)")
@click.option("--method", default=None,
              help="How it was paid, e.g. 'bank transfer'")
@click.option("--note", default=None, help="Optional memo")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the recorded payout as one CSV row to "
                   "PATH ('-' prints the CSV instead of the text line)")
def payout_record(freelancer_id, amount, currency, paid_at, method, note,
                  csv_path):
    """Record a payout to a freelancer.

    Bookkeeping only — nothing is transferred. The amount is refused
    when it exceeds what the agency has collected for that freelancer
    in that currency (collected from the payment ledger minus payouts
    already recorded); you cannot pay out money you have not received.
    `--csv PATH` also writes the recorded payout as a spreadsheet:
    one row with the payout id, the freelancer, the currency, the
    amount, the paid date, the method, and the note — the audit
    artifact of the manual payout, like `payout settle --csv` is for
    a pay run. `-` prints the CSV instead of the text line.
    """
    amount_cents = _amount_to_cents(amount)
    db = _db()
    try:
        rec = db.record_payout(freelancer_id, amount_cents,
                               currency=currency, paid_at=paid_at,
                               method=method, note=note)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    freelancer = db.get_freelancer(freelancer_id)
    csv_text = (payout_record_csv(
        rec, freelancer["name"] if freelancer else "")
        if csv_path else None)
    db.close()
    if csv_path and _csv_stdout(csv_path, csv_text):
        return
    click.echo(f"payout #{rec['id']}: freelancer #{freelancer_id} "
               f"{rec['currency']} {rec['amount_cents'] / 100:,.2f} "
               f"on {rec['paid_at'][:10]}"
               + (f"  ({rec['method']})" if rec["method"] else ""))
    if csv_path:
        click.echo(f"wrote payout record CSV: {csv_path} (1 row)")


@payout.command("list")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only show payouts for this freelancer")
@click.option("--currency", default=None,
              help="Only show payouts in this currency code "
                   "(case-insensitive)")
@click.option("--method", default=None,
              help="Only show payouts recorded with exactly this "
                   "method (case-insensitive), e.g. 'bank transfer'")
@click.option("--as-of", "as_of", default=None,
              help="Project payout timing as of YYYY-MM-DD "
                   "(default: today)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the payout ledger as CSV to PATH "
                   "('-' prints the CSV instead of the text list)")
def payout_list(freelancer_id, currency, method, as_of, csv_path):
    """List recorded payouts, newest first.

    `--freelancer`, `--currency` (case-insensitive code), and
    `--method` (exact method text, case-insensitive — `bank` does
    not match `bank transfer`, and a payout with no method recorded
    never matches) restrict the ledger and combine (AND); a
    filtered result with nothing in it prints `no payouts found`
    instead of silence (an unfiltered empty ledger still prints
    nothing, as before).

    Each freelancer's most recent payout line also carries payout
    timing, taken from the same `agency summary` rows (derived from
    the exact `payout due` / `overdue` rules as of `--as-of`, default
    today): due, overdue (with the missed run date), upcoming,
    settled, or no schedule — rolled up across the freelancer's
    currencies with the same overdue-beats-due-beats-upcoming
    precedence `payout schedule` uses, so the ledger itself answers
    "does this freelancer need paying again now" without
    cross-checking `payout due` and `payout overdue`. The timing
    appears once per freelancer, on their newest payout; older rows
    for the same freelancer carry no phrase. Freelancers with no
    billable invoices carry no timing phrase. An invalid `--as-of`
    is a clean error, not a traceback. The `--csv` export writes
    exactly the listed rows as a spreadsheet: one row per payout
    with the same timing in trailing `payout_status` /
    `payout_date` columns, on the newest listed row per freelancer
    only — projected with `--as-of` like the text lines. An empty
    ledger exports a header-only CSV. Read-only.
    """
    db = _db()
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    try:
        timing = payout_schedule_timing(db, freelancer_id, as_of=as_of)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    rows = db.list_payouts(freelancer_id, currency=currency,
                           method=method)
    csv_text = payouts_csv(rows, timing) if csv_path else None
    db.close()
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    if not rows and (freelancer_id is not None
                     or (currency or "").strip()
                     or (method or "").strip()):
        click.echo("no payouts found")
    seen: set[int] = set()
    for p in rows:
        timing_txt = ""
        fid = p["freelancer_id"]
        if fid not in seen:
            # Newest-first rows: the first row per freelancer is
            # their most recent payout, so the timing appears once.
            seen.add(fid)
            t = timing.get(fid, {})
            status = t.get("payout_status")
            count = t.get("payout_currencies") or 0
            many = f" ({count} currencies, " if count > 1 else " ("
            if status == "overdue":
                timing_txt = (f"  payout overdue"
                              f"{many}missed {t['missed_payout_date']})")
            elif status == "due":
                timing_txt = (f"  payout due"
                              f"{many}next payout {t['next_payout_date']})")
            elif status == "upcoming":
                timing_txt = (f"  payout upcoming"
                              f"{many}next payout {t['next_payout_date']})")
            elif status == "settled":
                timing_txt = "  payout settled"
            elif status == "no schedule":
                timing_txt = "  payout no schedule"
        click.echo(f"#{p['id']:>3}  {p['freelancer_name']:<25} "
                   f"{p['currency']} {p['amount_cents'] / 100:>12,.2f}  "
                   f"{p['paid_at'][:10]}"
                   f"{('  ' + p['method']) if p['method'] else ''}"
                   f"{('  \"' + p['note'] + '\"') if p['note'] else ''}"
                   + timing_txt)
    if csv_path:
        click.echo(f"wrote payout list CSV: {csv_path} "
                   f"({len(rows)} rows)")

@payout.command("show")
@click.argument("payout_id", type=int)
@click.option("--as-of", "as_of", default=None,
              help="Project payout timing as of YYYY-MM-DD "
                   "(default: today)")
def payout_show(payout_id, as_of):
    """Show one payout in full, without opening the dashboard.

    Amount, paid date, method and note (shown as `(none)` when
    unset), the freelancer with contact, split and schedule, where
    this payout sits in that freelancer's ledger for its currency
    (paid out before it, including it, and in total), the
    freelancer's billed / collected / outstanding / paid out /
    still owed in that currency with the split share when one is
    set (the exact `freelancer show` / `agency summary` numbers,
    currencies never mixed), and the payout timing for that
    currency. `--as-of` projects the timing to that day; an invalid
    date and an unknown payout are clean errors. Read-only:
    recording a payout is still `payout record`.
    """
    if as_of:
        try:
            date.fromisoformat(as_of[:10])
        except ValueError:
            raise click.ClickException(
                f"bad --as-of date {as_of!r} \u2014 use YYYY-MM-DD")
    db = _db()
    try:
        summary = payout_summary(db, payout_id, as_of=as_of)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    db.close()
    pay = summary["payout"]
    cur = pay["currency"]
    free = summary["freelancer"]
    name = free["name"] if free else f"#{pay['freelancer_id']}"
    click.echo(f"payout #{pay['id']}: "
               f"{money(pay['amount_cents'], cur)} to {name} "
               f"(#{pay['freelancer_id']})")
    click.echo(f"  paid: {pay['paid_at'][:10]} "
               f"via {pay['method'] or '(none)'}")
    click.echo(f"  note: {pay['note'] or '(none)'}")
    if free:
        contact = free["email"] or "(no email)"
        split = (f"split {_fmt_split(free['split_pct'])}"
                 if free["split_pct"] is not None else "no split set")
        click.echo(f"  freelancer: {free['name']} <{contact}>; "
                   f"{split}; schedule "
                   f"{_fmt_schedule(free['payout_cadence'], free['payout_day'])}")
    click.echo(
        f"  ledger: payout {summary['ledger_position']} of "
        f"{summary['ledger_count']} in {cur} for this freelancer; "
        f"{money(summary['paid_out_before_cents'], cur)} paid out "
        f"before it, "
        f"{money(summary['paid_out_including_cents'], cur)} "
        f"including it, "
        f"{money(summary['paid_out_total_cents'], cur)} paid out "
        f"in total")
    e = summary["earnings"]
    click.echo(
        f"  {cur}: billed {money(e['invoiced_cents'], cur)}, "
        f"collected {money(e['collected_cents'], cur)}, "
        f"outstanding {money(e['outstanding_cents'], cur)}, "
        f"paid out {money(e['paid_out_cents'], cur)}, "
        f"still owed {money(e['still_owed_cents'], cur)}")
    if e["expected_payout_cents"] is not None:
        click.echo(
            f"  split share: expected "
            f"{money(e['expected_payout_cents'], cur)} of collected, "
            f"still due to freelancer "
            f"{money(e['still_due_to_freelancer_cents'], cur)}")
    t = summary["timing"]
    status = t["payout_status"]
    if status == "overdue":
        phrase = f"overdue (missed {t['missed_payout_date']})"
    elif status in ("due", "upcoming"):
        phrase = f"{status} (next payout {t['next_payout_date']})"
    elif status:
        phrase = status
    else:
        phrase = f"n/a (no billable invoices in {cur})"
    click.echo(f"  payout timing: {phrase} as of {summary['as_of']}")


@payout.command("suggest")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only suggest payouts for this freelancer")
@click.option("--currency", default=None, metavar="CODE",
              help="Only suggest payouts in this currency code "
                   "(case-insensitive)")
@click.option("--as-of", "as_of", default=None,
              help="Project payout timing as of YYYY-MM-DD "
                   "(default: today)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the suggestions as CSV to PATH "
                   "('-' prints the CSV instead of the text list)")
def payout_suggest(freelancer_id, currency, as_of, csv_path):
    """Suggest what to pay each freelancer next, per currency.

    Derived from collected earnings and the payout ledger — read-only,
    nothing is recorded or transferred. With a revenue split set, the
    suggestion is the freelancer's still-due share; without a split it
    reports what the agency still holds for them instead. Each line
    also carries payout timing, taken from the same `payout due` /
    `overdue` rules as of `--as-of` (default today): due, overdue
    (with the missed run date), upcoming, or no schedule — so the
    answer to "what do I pay next" also answers "does it need paying
    now" without cross-checking `payout due` and `payout overdue`.
    The `--csv` export writes the same suggestions as a spreadsheet:
    one row per suggestion per currency with the same columns the
    text lines print (freelancer, currency, the still-due share — or
    the still-held balance when no split is set — collected, paid out,
    and the split) plus the same timing in trailing `payout_status` /
    `payout_date` columns. An empty suggestion list exports a
    header-only CSV. `--currency CODE` (case-insensitive, a blank
    code is no restriction) restricts the suggestions to one currency
    and combines (AND) with `--freelancer`, so the list previews
    exactly what `payout settle --currency CODE` would record.
    Record all suggestions at once with
    `payout settle`, or one amount by hand with `payout record`,
    which enforces its own guard.
    """
    db = _db()
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    try:
        rows = payout_suggestions(db, freelancer_id,
                                  currency=currency)
        timing = payout_suggestion_timing(db, freelancer_id, as_of=as_of)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    csv_text = payout_suggestions_csv(rows, timing) if csv_path else None
    db.close()
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    if not rows:
        click.echo("no payout suggestions")
        if csv_path:
            click.echo(f"wrote payout suggest CSV: {csv_path} "
                       f"({len(rows)} rows)")
        return
    for r in rows:
        t = timing.get((r["freelancer_id"], r["currency"]), {})
        status = t.get("payout_status")
        if status == "overdue":
            timing_txt = (f"  payout overdue "
                          f"(missed {t['missed_payout_date']})")
        elif status == "due":
            timing_txt = (f"  payout due "
                          f"(next payout {t['next_payout_date']})")
        elif status == "upcoming":
            timing_txt = (f"  payout upcoming "
                          f"(next payout {t['next_payout_date']})")
        else:  # "no schedule"
            timing_txt = "  payout no schedule"
        if r["suggested_cents"] is not None:
            click.echo(f"#{r['freelancer_id']:>3}  {r['freelancer_name']:<25} "
                       f"{r['currency']} {r['suggested_cents'] / 100:>12,.2f}  "
                       f"({_fmt_split(r['split_pct'])} of "
                       f"{r['collected_cents'] / 100:,.2f} collected, "
                       f"{r['paid_out_cents'] / 100:,.2f} already paid)"
                       + timing_txt)
        else:
            click.echo(f"#{r['freelancer_id']:>3}  {r['freelancer_name']:<25} "
                       f"{r['currency']} {r['available_cents'] / 100:>12,.2f}  "
                       f"(available — no split set; set one with "
                       f"`freelancer set-split` for a share suggestion)"
                       + timing_txt)
    if csv_path:
        click.echo(f"wrote payout suggest CSV: {csv_path} "
                   f"({len(rows)} rows)")


@payout.command("settle")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only settle payouts for this freelancer")
@click.option("--currency", default=None,
              help="Only settle payouts in this currency")
@click.option("--method", default=None,
              help="How it was paid, e.g. 'bank transfer'")
@click.option("--paid-at", "paid_at", default=None,
              help="Payout date YYYY-MM-DD (default: now)")
@click.option("--dry-run", is_flag=True, default=False,
              help="Show what would be recorded without writing anything")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the run as a spreadsheet: one row per "
                   "suggestion (settled / would settle / skipped); "
                   "'-' prints it to stdout instead of the text lines")
def payout_settle(freelancer_id, currency, method, paid_at, dry_run,
                  csv_path):
    """Record every suggested payout at once.

    Slice #6 answered "what do I pay next?" per freelancer per currency;
    this records that answer: one payout per suggestion, for the
    suggested amount, through the same `payout record` guard (a
    suggestion can never exceed what was collected and unpaid, so the
    guard cannot refuse a fresh suggestion). Bookkeeping only — nothing
    is transferred. Freelancers with no split set have no share to
    settle, so they are skipped with a count, not guessed at: set a
    split with `freelancer set-split`, or record their amount by hand
    with `payout record`.

    The `--csv` export writes the same run as a spreadsheet: one row
    per suggestion in the same order the text lines print them, with
    the freelancer, the currency, the settled amount, the recorded
    payout's id, paid date, and method (empty on a dry run), the
    outcome (settled / would settle / skipped), and the skip reason
    in the note column. It composes with `--dry-run`, so the preview
    is archivable exactly like the live run. `-` prints the CSV to
    stdout instead of the text lines; a file path writes the file and
    still prints the text lines with a `wrote payout settle CSV`
    note. An empty run exports a header-only CSV.
    """
    db = _db()
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    rows = payout_suggestions(db, freelancer_id, currency=currency)
    settleable = [r for r in rows if r["suggested_cents"] is not None]
    skipped = len(rows) - len(settleable)
    results = []
    for r in rows:
        if r["suggested_cents"] is None:
            results.append({
                "freelancer_id": r["freelancer_id"],
                "freelancer_name": r["freelancer_name"],
                "currency": r["currency"],
                "amount_cents": None,
                "skipped": "no split set",
                "pay_run_date": "",
            })
            continue
        if dry_run:
            if csv_path != "-":
                click.echo(f"would settle: #{r['freelancer_id']:>3}  "
                           f"{r['freelancer_name']:<25} "
                           f"{r['currency']} {r['suggested_cents'] / 100:>12,.2f}")
            results.append({
                "freelancer_id": r["freelancer_id"],
                "freelancer_name": r["freelancer_name"],
                "currency": r["currency"],
                "amount_cents": r["suggested_cents"],
                "skipped": None,
                "pay_run_date": "",
            })
            continue
        try:
            rec = db.record_payout(r["freelancer_id"],
                                   r["suggested_cents"],
                                   currency=r["currency"],
                                   paid_at=paid_at, method=method)
        except ValueError as e:
            db.close()
            raise click.ClickException(str(e))
        if csv_path != "-":
            click.echo(f"settled payout #{rec['id']}: "
                       f"freelancer #{r['freelancer_id']} "
                       f"{rec['currency']} {rec['amount_cents'] / 100:,.2f} "
                       f"on {rec['paid_at'][:10]}"
                       + (f"  ({rec['method']})" if rec["method"] else ""))
        results.append({
            "freelancer_id": r["freelancer_id"],
            "freelancer_name": r["freelancer_name"],
            "currency": r["currency"],
            "amount_cents": r["suggested_cents"],
            "payout_id": rec["id"],
            "paid_date": rec["paid_at"][:10],
            "method": rec["method"],
            "skipped": None,
            "pay_run_date": "",
        })
    csv_text = (settle_payouts_csv(results, dry_run=dry_run)
                if csv_path else None)
    db.close()
    if csv_path and _csv_stdout(csv_path, csv_text):
        return
    if not settleable:
        if rows:
            click.echo(f"no payouts to settle: {skipped} suggestion(s) "
                       f"need a split first "
                       f"(`freelancer set-split`) or a manual "
                       f"`payout record`")
        else:
            click.echo("no payouts to settle")
    elif dry_run:
        click.echo(f"dry run: {len(settleable)} payout(s) would be "
                   f"recorded, nothing written")
    elif skipped:
        click.echo(f"settled {len(settleable)} payout(s); skipped "
                   f"{skipped} without a split set")
    if csv_path:
        click.echo(f"wrote payout settle CSV: {csv_path} "
                   f"({len(results)} rows)")


@payout.command("schedule")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only show the schedule for this freelancer")
@click.option("--as-of", "as_of", default=None,
              help="Project next payout dates as of YYYY-MM-DD "
                   "(default: today)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the schedules as CSV to PATH "
                   "('-' prints the CSV instead of the text list)")
def payout_schedule_cmd(freelancer_id, as_of, csv_path):
    """Show each freelancer's payout schedule and next payout date.

    Derived from the schedule set with `freelancer set-schedule` —
    read-only, nothing is recorded or transferred. Freelancers with
    no schedule set are listed as such, so the roster's gaps are
    visible at a glance. Each line also carries payout timing, taken
    from the same `agency summary` rows (derived from the exact
    `payout due` / `overdue` rules as of `--as-of`, default today):
    due, overdue (with the missed run date), upcoming, settled, or
    no schedule — the most urgent status across the freelancer's
    currencies, so the roster's pay-run view also answers \"does this
    freelancer need paying now\" without cross-checking `payout due`
    and `payout overdue`. Freelancers with no billable invoices
    carry no timing phrase. An invalid `--as-of` is a clean error,
    not a traceback. The `--csv` export writes the same schedules as
    a spreadsheet: one row per roster freelancer with the same
    columns the text lines print (freelancer, schedule cadence and
    day, next payout date) plus the same timing in trailing
    `payout_status` / `payout_date` columns. An empty roster exports
    a header-only CSV.
    """
    db = _db()
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    try:
        rows = payout_schedule(db, freelancer_id, as_of=as_of)
        timing = payout_schedule_timing(db, freelancer_id, as_of=as_of)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    csv_text = payout_schedule_csv(rows, timing) if csv_path else None
    db.close()
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    if not rows:
        click.echo("no freelancers on the roster")
        if csv_path:
            click.echo(f"wrote payout schedule CSV: {csv_path} "
                       f"({len(rows)} rows)")
        return
    for r in rows:
        t = timing.get(r["freelancer_id"], {})
        status = t.get("payout_status")
        count = t.get("payout_currencies") or 0
        many = f" ({count} currencies, " if count > 1 else " ("
        if status == "overdue":
            timing_txt = (f"  payout overdue"
                          f"{many}missed {t['missed_payout_date']})")
        elif status == "due":
            timing_txt = (f"  payout due"
                          f"{many}next payout {t['next_payout_date']})")
        elif status == "upcoming":
            timing_txt = (f"  payout upcoming"
                          f"{many}next payout {t['next_payout_date']})")
        elif status == "settled":
            timing_txt = "  payout settled"
        elif status == "no schedule":
            timing_txt = "  payout no schedule"
        else:
            timing_txt = ""
        if r["next_payout_date"] is None:
            click.echo(f"#{r['freelancer_id']:>3}  "
                       f"{r['freelancer_name']:<25} no schedule set"
                       + timing_txt)
        else:
            sched = _fmt_schedule(r["payout_cadence"], r["payout_day"])
            click.echo(f"#{r['freelancer_id']:>3}  "
                       f"{r['freelancer_name']:<25} "
                       f"{sched:<22} next payout "
                       f"{r['next_payout_date']}"
                       + timing_txt)
    if csv_path:
        click.echo(f"wrote payout schedule CSV: {csv_path} "
                   f"({len(rows)} rows)")


@payout.command("due")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only show payouts due for this freelancer")
@click.option("--as-of", "as_of", default=None,
              help="Pay-run date YYYY-MM-DD (default: today)")
@click.option("--within-days", "within_days", type=int, default=0,
              help="Also include payouts due within this many days "
                   "after --as-of (default: 0, due on the day only)")
@click.option("--currency", default=None, metavar="CODE",
              help="Only show payouts due in this currency code "
                   "(case-insensitive; blank = no restriction)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the pay run as CSV to PATH "
                   "('-' prints the CSV instead of the text list)")
def payout_due_cmd(freelancer_id, as_of, within_days, currency,
                   csv_path):
    """Show the payouts due on this pay run.

    The join of `payout schedule` and `payout suggest`: a scheduled
    freelancer whose next payout date falls on (or, with
    --within-days, within that many days after) the pay-run date,
    and who still has an actionable payout — a still-due split
    share, or a still-held balance when no split is set. Unscheduled
    freelancers are never due, and a due date with nothing to pay
    produces no row. The `--csv` export writes the same pay run as
    a spreadsheet: one row per due freelancer per currency with the
    same columns the text list prints (freelancer, currency, the
    still-due share or — with no split set — the still-held balance,
    the schedule, and the next payout date). An empty pay run
    exports a header-only CSV. `--currency CODE` (case-insensitive,
    a blank code is no restriction) restricts the pay run to one
    currency and combines (AND) with `--freelancer`, so the list
    previews exactly what `payout settle-due --currency CODE`
    would record. Read-only: record the run with
    `payout settle-due` (just this pay run) or `payout settle`
    (the whole book), which enforce their own guards.
    """
    db = _db()
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    try:
        rows = payout_due(db, freelancer_id, as_of=as_of,
                          within_days=within_days, currency=currency)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    roster_empty = not db.list_freelancers()
    csv_text = pay_run_csv(rows) if csv_path else None
    db.close()
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    if roster_empty:
        click.echo("no freelancers on the roster")
    elif not rows:
        click.echo("no payouts due")
    else:
        for r in rows:
            sched = _fmt_schedule(r["payout_cadence"], r["payout_day"])
            if r["suggested_cents"] is not None:
                click.echo(f"#{r['freelancer_id']:>3}  "
                           f"{r['freelancer_name']:<25} "
                           f"{r['currency']} "
                           f"{r['suggested_cents'] / 100:>12,.2f}  "
                           f"due {r['next_payout_date']} ({sched})")
            else:
                click.echo(f"#{r['freelancer_id']:>3}  "
                           f"{r['freelancer_name']:<25} "
                           f"{r['currency']} "
                           f"{r['available_cents'] / 100:>12,.2f}  "
                           f"due {r['next_payout_date']} ({sched}) "
                           f"(available — no split set)")
    if csv_path:
        click.echo(f"wrote payout due CSV: {csv_path} "
                   f"({len(rows)} rows)")


@payout.command("overdue")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only show overdue payouts for this freelancer")
@click.option("--as-of", "as_of", default=None,
              help="Pay-run date YYYY-MM-DD (default: today)")
@click.option("--currency", default=None, metavar="CODE",
              help="Only show overdue payouts in this currency code "
                   "(case-insensitive; blank = no restriction)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the missed pay runs as CSV to PATH "
                   "('-' prints the CSV instead of the text list)")
def payout_overdue_cmd(freelancer_id, as_of, currency, csv_path):
    """Show payouts overdue from a missed pay run.

    The backward half of `payout due`: a scheduled freelancer whose
    most recent scheduled payout date has already passed, who still
    has an actionable payout — a still-due split share, or a
    still-held balance when no split is set — and who has nothing
    recorded for that currency since that missed date. A freelancer
    due on the pay-run date itself appears in `payout due`, not here,
    and money collected since the last run waits for the next run.
    The `--csv` export writes the same missed runs as a spreadsheet:
    one row per overdue freelancer per currency with the same columns
    the text list prints (freelancer, currency, the still-due share
    or — with no split set — the still-held balance, the schedule,
    the missed payout date, and the next payout date). An empty
    missed run exports a header-only CSV. `--currency CODE`
    (case-insensitive, a blank code is no restriction) restricts
    the missed runs to one currency and combines (AND) with
    `--freelancer`, so the list previews exactly what
    `payout settle-overdue --currency CODE` would record.
    Read-only: record a missed
    run with `payout settle-overdue` (just the missed runs) or
    `payout record` (one amount by hand) or `payout settle` (the
    whole book).
    """
    db = _db()
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    try:
        rows = payout_overdue(db, freelancer_id, as_of=as_of,
                              currency=currency)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    roster_empty = not db.list_freelancers()
    csv_text = pay_run_csv(rows) if csv_path else None
    db.close()
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    if roster_empty:
        click.echo("no freelancers on the roster")
    elif not rows:
        click.echo("no overdue payouts")
    else:
        for r in rows:
            sched = _fmt_schedule(r["payout_cadence"], r["payout_day"])
            if r["suggested_cents"] is not None:
                click.echo(f"#{r['freelancer_id']:>3}  "
                           f"{r['freelancer_name']:<25} "
                           f"{r['currency']} "
                           f"{r['suggested_cents'] / 100:>12,.2f}  "
                           f"missed {r['missed_payout_date']} ({sched}), "
                           f"next payout {r['next_payout_date']}")
            else:
                click.echo(f"#{r['freelancer_id']:>3}  "
                           f"{r['freelancer_name']:<25} "
                           f"{r['currency']} "
                           f"{r['available_cents'] / 100:>12,.2f}  "
                           f"missed {r['missed_payout_date']} ({sched}), "
                           f"next payout {r['next_payout_date']} "
                           f"(available — no split set)")
    if csv_path:
        click.echo(f"wrote payout overdue CSV: {csv_path} "
                   f"({len(rows)} rows)")


@payout.command("settle-due")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only settle payouts due for this freelancer")
@click.option("--as-of", "as_of", default=None,
              help="Pay-run date YYYY-MM-DD (default: today)")
@click.option("--within-days", "within_days", type=int, default=0,
              help="Also settle payouts due within this many days "
                   "after --as-of (default: 0, due on the day only)")
@click.option("--currency", default=None,
              help="Only settle payouts due in this currency")
@click.option("--method", default=None,
              help="How it was paid, e.g. 'bank transfer'")
@click.option("--paid-at", "paid_at", default=None,
              help="Payout date YYYY-MM-DD (default: now)")
@click.option("--dry-run", is_flag=True, default=False,
              help="Show what would be recorded without writing anything")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the run as a spreadsheet: one row per "
                   "due suggestion (settled / would settle / skipped); "
                   "'-' prints it to stdout instead of the text lines")
def payout_settle_due(freelancer_id, as_of, within_days, currency,
                      method, paid_at, dry_run, csv_path):
    """Record the payouts due on this pay run.

    Slice #10 listed the pay run; this records it: one payout per due
    row, for the suggested amount, through the same `payout record`
    guard (a due suggestion can never exceed what was collected and
    unpaid, so the guard cannot refuse a fresh one). Unlike `payout
    settle`, which settles the whole book, this settles only the
    freelancers whose payout date has arrived — a freelancer whose
    schedule says next week keeps their suggestion until their own pay
    run. Bookkeeping only — nothing is transferred. Freelancers with
    no split set have no share to settle, so they are skipped with a
    count, not guessed at: set a split with `freelancer set-split`,
    or record their amount by hand with `payout record`. A second
    settle-due on the same pay run is a no-op, so nothing is
    double-paid.

    The `--csv` export writes the same run as a spreadsheet: one row
    per due suggestion in the same order the text lines print them,
    with the freelancer, the currency, the settled amount, the
    recorded payout's id, paid date, and method (empty on a dry
    run), the outcome (settled / would settle / skipped), the pay-run
    date the row settles, and the skip reason in the note column. It
    composes with `--dry-run`, so the preview is archivable exactly
    like the live run. `-` prints the CSV to stdout instead of the
    text lines; a file path writes the file and still prints the text
    lines with a `wrote payout settle-due CSV` note. An empty run
    exports a header-only CSV.
    """
    db = _db()
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    try:
        rows = payout_due(db, freelancer_id, as_of=as_of,
                          within_days=within_days, currency=currency)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    roster_empty = not db.list_freelancers()
    settleable = [r for r in rows if r["suggested_cents"] is not None]
    skipped = len(rows) - len(settleable)
    if roster_empty:
        csv_text = (settle_payouts_csv([], dry_run=dry_run)
                    if csv_path else None)
        db.close()
        if csv_path and _csv_stdout(csv_path, csv_text):
            return
        click.echo("no freelancers on the roster")
        if csv_path:
            click.echo(f"wrote payout settle-due CSV: {csv_path} (0 rows)")
        return
    results = []
    for r in rows:
        if r["suggested_cents"] is None:
            results.append({
                "freelancer_id": r["freelancer_id"],
                "freelancer_name": r["freelancer_name"],
                "currency": r["currency"],
                "amount_cents": None,
                "skipped": "no split set",
                "pay_run_date": r["next_payout_date"],
            })
            continue
        if dry_run:
            if csv_path != "-":
                click.echo(f"would settle: #{r['freelancer_id']:>3}  "
                           f"{r['freelancer_name']:<25} "
                           f"{r['currency']} {r['suggested_cents'] / 100:>12,.2f}  "
                           f"due {r['next_payout_date']}")
            results.append({
                "freelancer_id": r["freelancer_id"],
                "freelancer_name": r["freelancer_name"],
                "currency": r["currency"],
                "amount_cents": r["suggested_cents"],
                "skipped": None,
                "pay_run_date": r["next_payout_date"],
            })
            continue
        try:
            rec = db.record_payout(r["freelancer_id"],
                                   r["suggested_cents"],
                                   currency=r["currency"],
                                   paid_at=paid_at, method=method)
        except ValueError as e:
            db.close()
            raise click.ClickException(str(e))
        if csv_path != "-":
            click.echo(f"settled payout #{rec['id']}: "
                       f"freelancer #{r['freelancer_id']} "
                       f"{rec['currency']} {rec['amount_cents'] / 100:,.2f} "
                       f"on {rec['paid_at'][:10]}"
                       + (f"  ({rec['method']})" if rec["method"] else ""))
        results.append({
            "freelancer_id": r["freelancer_id"],
            "freelancer_name": r["freelancer_name"],
            "currency": r["currency"],
            "amount_cents": r["suggested_cents"],
            "payout_id": rec["id"],
            "paid_date": rec["paid_at"][:10],
            "method": rec["method"],
            "skipped": None,
            "pay_run_date": r["next_payout_date"],
        })
    csv_text = (settle_payouts_csv(results, dry_run=dry_run)
                if csv_path else None)
    db.close()
    if csv_path and _csv_stdout(csv_path, csv_text):
        return
    if not settleable:
        if rows:
            click.echo(f"no payouts to settle: {skipped} suggestion(s) "
                       f"need a split first "
                       f"(`freelancer set-split`) or a manual "
                       f"`payout record`")
        else:
            click.echo("no payouts due")
    elif dry_run:
        click.echo(f"dry run: {len(settleable)} payout(s) would be "
                   f"recorded, nothing written")
    elif skipped:
        click.echo(f"settled {len(settleable)} payout(s); skipped "
                   f"{skipped} without a split set")
    if csv_path:
        click.echo(f"wrote payout settle-due CSV: {csv_path} "
                   f"({len(results)} rows)")


@payout.command("settle-overdue")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only settle overdue payouts for this freelancer")
@click.option("--as-of", "as_of", default=None,
              help="Pay-run date YYYY-MM-DD (default: today)")
@click.option("--currency", default=None,
              help="Only settle overdue payouts in this currency")
@click.option("--method", default=None,
              help="How it was paid, e.g. 'bank transfer'")
@click.option("--paid-at", "paid_at", default=None,
              help="Payout date YYYY-MM-DD (default: now)")
@click.option("--dry-run", is_flag=True, default=False,
              help="Show what would be recorded without writing anything")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the run as a spreadsheet: one row per "
                   "overdue suggestion (settled / would settle / "
                   "skipped); '-' prints it to stdout instead of the "
                   "text lines")
def payout_settle_overdue(freelancer_id, as_of, currency,
                          method, paid_at, dry_run, csv_path):
    """Record the payouts overdue from missed pay runs.

    Slice #12 listed the missed runs; this records them: one payout
    per overdue row, for the suggested amount, through the same
    `payout record` guard (an overdue suggestion can never exceed
    what was collected and unpaid, so the guard cannot refuse a
    fresh one). Unlike `payout settle-due`, which settles only the
    pay run whose date has arrived, this settles only the runs
    already missed — a freelancer due on the pay-run date itself
    stays in `payout settle-due`, and a freelancer paid at or after
    the missed run is not overdue at all. Bookkeeping only —
    nothing is transferred. Freelancers with no split set have no
    share to settle, so they are skipped with a count, not guessed
    at: set a split with `freelancer set-split`, or record their
    amount by hand with `payout record`. A second settle-overdue
    on the same missed runs is a no-op, so nothing is double-paid.

    The `--csv` export writes the same run as a spreadsheet: one row
    per overdue suggestion in the same order the text lines print
    them, with the freelancer, the currency, the settled amount, the
    recorded payout's id, paid date, and method (empty on a dry
    run), the outcome (settled / would settle / skipped), the missed
    pay-run date the row settles, and the skip reason in the note
    column. It composes with `--dry-run`, so the preview is
    archivable exactly like the live run. `-` prints the CSV to
    stdout instead of the text lines; a file path writes the file and
    still prints the text lines with a `wrote payout settle-overdue
    CSV` note. An empty run exports a header-only CSV.
    """
    db = _db()
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    try:
        rows = payout_overdue(db, freelancer_id, as_of=as_of,
                              currency=currency)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    roster_empty = not db.list_freelancers()
    settleable = [r for r in rows if r["suggested_cents"] is not None]
    skipped = len(rows) - len(settleable)
    if roster_empty:
        csv_text = (settle_payouts_csv([], dry_run=dry_run)
                    if csv_path else None)
        db.close()
        if csv_path and _csv_stdout(csv_path, csv_text):
            return
        click.echo("no freelancers on the roster")
        if csv_path:
            click.echo(f"wrote payout settle-overdue CSV: {csv_path} "
                       f"(0 rows)")
        return
    results = []
    for r in rows:
        if r["suggested_cents"] is None:
            results.append({
                "freelancer_id": r["freelancer_id"],
                "freelancer_name": r["freelancer_name"],
                "currency": r["currency"],
                "amount_cents": None,
                "skipped": "no split set",
                "pay_run_date": r["missed_payout_date"],
            })
            continue
        if dry_run:
            if csv_path != "-":
                click.echo(f"would settle: #{r['freelancer_id']:>3}  "
                           f"{r['freelancer_name']:<25} "
                           f"{r['currency']} {r['suggested_cents'] / 100:>12,.2f}  "
                           f"missed {r['missed_payout_date']}")
            results.append({
                "freelancer_id": r["freelancer_id"],
                "freelancer_name": r["freelancer_name"],
                "currency": r["currency"],
                "amount_cents": r["suggested_cents"],
                "skipped": None,
                "pay_run_date": r["missed_payout_date"],
            })
            continue
        try:
            rec = db.record_payout(r["freelancer_id"],
                                   r["suggested_cents"],
                                   currency=r["currency"],
                                   paid_at=paid_at, method=method)
        except ValueError as e:
            db.close()
            raise click.ClickException(str(e))
        if csv_path != "-":
            click.echo(f"settled payout #{rec['id']}: "
                       f"freelancer #{r['freelancer_id']} "
                       f"{rec['currency']} {rec['amount_cents'] / 100:,.2f} "
                       f"on {rec['paid_at'][:10]}"
                       + (f"  ({rec['method']})" if rec["method"] else ""))
        results.append({
            "freelancer_id": r["freelancer_id"],
            "freelancer_name": r["freelancer_name"],
            "currency": r["currency"],
            "amount_cents": r["suggested_cents"],
            "payout_id": rec["id"],
            "paid_date": rec["paid_at"][:10],
            "method": rec["method"],
            "skipped": None,
            "pay_run_date": r["missed_payout_date"],
        })
    csv_text = (settle_payouts_csv(results, dry_run=dry_run)
                if csv_path else None)
    db.close()
    if csv_path and _csv_stdout(csv_path, csv_text):
        return
    if not settleable:
        if rows:
            click.echo(f"no payouts to settle: {skipped} suggestion(s) "
                       f"need a split first "
                       f"(`freelancer set-split`) or a manual "
                       f"`payout record`")
        else:
            click.echo("no overdue payouts")
    elif dry_run:
        click.echo(f"dry run: {len(settleable)} payout(s) would be "
                   f"recorded, nothing written")
    elif skipped:
        click.echo(f"settled {len(settleable)} payout(s); skipped "
                   f"{skipped} without a split set")
    if csv_path:
        click.echo(f"wrote payout settle-overdue CSV: {csv_path} "
                   f"({len(results)} rows)")


# -- payment (money in) -----------------------------------------------
@cli.group()
def payment():
    """Inspect recorded payments from clients (money in)."""


@payment.command("list")
@click.option("--invoice", "invoice_id", type=int, default=None,
              help="Only show payments on this invoice")
@click.option("--client", "client_id", type=int, default=None,
              help="Only show payments from this client")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only show payments on invoices attributed to "
                   "this freelancer")
@click.option("--currency", default=None,
              help="Only show payments in this currency code "
                   "(case-insensitive)")
@click.option("--method", default=None,
              help="Only show payments recorded with exactly this "
                   "method (case-insensitive), e.g. 'bank transfer'")
@click.option("--as-of", "as_of", default=None,
              help="Project payout timing as of YYYY-MM-DD "
                   "(default: today)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the payment ledger as CSV to PATH "
                   "('-' prints the CSV instead of the text list)")
def payment_list_cmd(invoice_id, client_id, freelancer_id, currency,
                     method, as_of, csv_path):
    """List recorded payments, newest first.

    The money-in mirror of `payout list`: every payment clients
    made — including payments against invoices now paid in full
    or voided after payment, so the ledger reconciles — with the
    client, amount, paid date, invoice (kind and status), method
    and note, and the attributed freelancer carrying the same
    per-currency payout timing `payment show` appends (due /
    overdue with the missed run date / upcoming / settled / no
    schedule, from the same `agency summary` rows as of
    `--as-of`, default today; unassigned prints as unassigned
    with no timing phrase). `--invoice` / `--client` /
    `--freelancer`, `--currency` (case-insensitive code), and
    `--method` (exact method text, case-insensitive — `bank` does
    not match `bank transfer`, and a payment with no method
    recorded never matches) restrict the ledger and combine (AND);
    an unknown id or invalid `--as-of` is a clean error. A
    per-currency total of the listed payments closes the list
    (currencies never mixed); a filtered result with nothing in it
    prints `no payments found` (an unfiltered empty ledger still
    prints `no payments recorded`, as before).
    `--csv PATH` exports exactly the listed rows as a
    spreadsheet with the same timing in trailing
    `payout_status` / `payout_date` columns; `-` prints the CSV
    instead of the text list. Read-only: recording a payment is
    still `invoice record-payment` / `mark-paid`.
    """
    if as_of:
        try:
            date.fromisoformat(as_of[:10])
        except ValueError:
            raise click.ClickException(
                f"bad --as-of date {as_of!r} \u2014 use YYYY-MM-DD")
    db = _db()
    try:
        rows = payment_list(db, invoice_id=invoice_id,
                            client_id=client_id,
                            freelancer_id=freelancer_id,
                            currency=currency, method=method,
                            as_of=as_of)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    csv_text = payment_list_csv(rows) if csv_path else None
    db.close()
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    if not rows:
        filtered = (invoice_id is not None
                    or client_id is not None
                    or freelancer_id is not None
                    or (currency or "").strip()
                    or (method or "").strip())
        click.echo("no payments found" if filtered
                   else "no payments recorded")
    for p in rows:
        if p["freelancer_name"]:
            status = p["payout_status"]
            if status == "overdue":
                timing_txt = (f"  payout overdue "
                              f"(missed {p['missed_payout_date']})")
            elif status in ("due", "upcoming"):
                timing_txt = (f"  payout {status} "
                              f"(next payout "
                              f"{p['next_payout_date']})")
            elif status:
                timing_txt = f"  payout {status}"
            else:
                timing_txt = ""
            freelancer_txt = (f"  freelancer "
                              f"{p['freelancer_name']}" + timing_txt)
        else:
            freelancer_txt = "  freelancer unassigned"
        click.echo(f"#{p['id']:>3}  {p['client_name']:<25} "
                   f"{p['currency']} {p['amount_cents'] / 100:>12,.2f}  "
                   f"{p['paid_at'][:10]}  "
                   f"invoice #{p['invoice_id']} "
                   f"({p['invoice_kind']}, {p['invoice_status']})"
                   f"{('  ' + p['method']) if p['method'] else ''}"
                   f"{('  \"' + p['note'] + '\"') if p['note'] else ''}"
                   + freelancer_txt)
    totals: dict[str, list[int]] = {}
    for p in rows:
        entry = totals.setdefault(p["currency"], [0, 0])
        entry[0] += p["amount_cents"]
        entry[1] += 1
    for cur in sorted(totals):
        cents, count = totals[cur]
        click.echo(f"total: {cur} {cents / 100:,.2f} "
                   f"({count} payment{'s' if count != 1 else ''})")
    if csv_path:
        click.echo(f"wrote payment list CSV: {csv_path} "
                   f"({len(rows)} rows)")


@payment.command("show")
@click.argument("payment_id", type=int)
@click.option("--as-of", "as_of", default=None,
              help="Project late fees and payout timing as of "
                   "YYYY-MM-DD (default: today)")
def payment_show(payment_id, as_of):
    """Show one payment in full, without opening the dashboard.

    Amount, paid date, method and note (unset note shown as
    `(none)`), the invoice with its client, project and attributed
    freelancer (with the same per-currency payout timing
    `invoice show` appends, from the same `agency summary` rows;
    unassigned prints as unassigned), how the paid date sits
    against the due date (days late / early / on the due date),
    where this payment sits in the invoice's ledger (collected
    before it, including it, and in total; outstanding before it,
    after it, and now), and accrued late fees on the current
    outstanding balance under contract \u00a73 agreeing with
    `invoice late-fees`. `--as-of` projects the late-fee and
    payout-timing figures to that day; an invalid date and an
    unknown payment are clean errors. Read-only: recording a
    payment is still `invoice record-payment` / `mark-paid`.
    """
    if as_of:
        try:
            date.fromisoformat(as_of[:10])
        except ValueError:
            raise click.ClickException(
                f"bad --as-of date {as_of!r} \u2014 use YYYY-MM-DD")
    db = _db()
    try:
        summary = payment_summary(db, payment_id, as_of=as_of)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    db.close()
    pay = summary["payment"]
    inv = summary["invoice"]
    cur = inv["currency"]
    click.echo(f"payment #{pay['id']}: "
               f"{money(pay['amount_cents'], cur)} from "
               f"{inv['client_name']} on invoice "
               f"#{inv['id']} ({inv['kind']})")
    click.echo(f"  paid: {pay['paid_at'][:10]} "
               f"via {pay['method'] or '(none)'}")
    click.echo(f"  note: {pay['note'] or '(none)'}")
    contact = inv["client_email"] or "(no email)"
    click.echo(f"  client: {inv['client_name']} <{contact}>; "
               f"project {inv['project_title']}")
    if inv["freelancer_name"]:
        t = summary["timing"]
        status = t["payout_status"]
        if status == "overdue":
            timing_txt = (f"  payout overdue "
                          f"(missed {t['missed_payout_date']})")
        elif status in ("due", "upcoming"):
            timing_txt = (f"  payout {status} "
                          f"(next payout {t['next_payout_date']})")
        elif status:
            timing_txt = f"  payout {status}"
        else:
            timing_txt = ""
        click.echo(f"  freelancer: {inv['freelancer_name']}"
                   + timing_txt)
    else:
        click.echo("  freelancer: unassigned")
    if inv["due_date"]:
        delta = summary["days_vs_due"]
        if delta > 0:
            due_txt = (f"paid {delta} day{'s' if delta != 1 else ''} "
                       f"late")
        elif delta < 0:
            due_txt = (f"paid {-delta} "
                       f"day{'s' if delta != -1 else ''} early")
        else:
            due_txt = "paid on the due date"
        click.echo(f"  invoice: #{inv['id']} {inv['status']}, "
                   f"due {inv['due_date'][:10]} ({due_txt})")
    else:
        click.echo(f"  invoice: #{inv['id']} {inv['status']}, "
                   f"no due date")
    click.echo(
        f"  ledger: payment {summary['ledger_position']} of "
        f"{summary['ledger_count']} on this invoice; "
        f"{money(summary['collected_before_cents'], cur)} collected "
        f"before it, "
        f"{money(summary['collected_including_cents'], cur)} "
        f"including it, "
        f"{money(summary['collected_total_cents'], cur)} collected "
        f"in total")
    click.echo(
        f"  outstanding: "
        f"{money(summary['outstanding_before_cents'], cur)} before "
        f"it, {money(summary['outstanding_after_cents'], cur)} "
        f"after it, {money(inv['outstanding_cents'], cur)} now")
    click.echo(
        f"  {cur}: amount {money(inv['amount_cents'], cur)}, "
        f"paid {money(inv['paid_cents'], cur)}, "
        f"outstanding {money(inv['outstanding_cents'], cur)}")
    fees = summary["late_fees"]
    click.echo(
        f"  late fees: {money(fees['fees_cents'], cur)} accrued "
        f"as of {summary['as_of']} "
        f"(total due {money(fees['total_cents'], cur)})")


# -- agency (agency mode) ---------------------------------------------
@cli.group()
def agency():
    """Whole-book agency views (agency roster)."""


@agency.command("summary")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only summarize this freelancer")
@click.option("--currency", default=None,
              help="Only summarize this currency code "
                   "(case-insensitive)")
@click.option("--as-of", "as_of", default=None,
              help="Project payout timing as of YYYY-MM-DD "
                   "(default: today)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the whole-book view as CSV to PATH "
                   "('-' prints the CSV instead of the text summary)")
def agency_summary_cmd(freelancer_id, currency, as_of, csv_path):
    """Summarize the whole agency book, per freelancer per currency.

    One section per roster freelancer: billed, collected, outstanding,
    paid out, and still owed per currency, plus the suggested payout
    (the still-due split share) where one exists — followed by per
    currency totals across the roster. Each currency line also carries
    payout timing: the freelancer's schedule, next payout date, and
    whether that currency is due, overdue, upcoming, settled, or has
    no schedule — so the book answers "who needs paying when" without
    cross-checking `payout due` and `payout overdue`. Each TOTALS line
    carries the same timing rolled up across the roster for that
    currency — the most urgent status (overdue beats due beats
    upcoming), with the freelancer count and the earliest missed or
    next payout date — or nothing when the currency mixes settled and
    unscheduled freelancers and no single status describes it.
    `payout suggest` lists only actionable rows and `freelancer show`
    covers one freelancer at a time; this is the whole book at a
    glance. The `--csv` export writes the same view as a spreadsheet:
    one row per freelancer per currency plus one TOTALS row per
    currency, with the same money columns and the same timing
    (`payout_status` / `payout_date`) on every row — projected with
    `--as-of` like the text lines. `--currency CODE` restricts the
    summary (and its TOTALS) to one currency — case-insensitive,
    surrounding space ignored, a blank code is no restriction — and
    combines (AND) with `--freelancer`; a filtered result with
    nobody in it prints `no freelancers found` (an unfiltered empty
    roster still prints `no freelancers on the roster`, as before;
    the `--csv -` form still prints a header-only CSV with no text
    line). Read-only: nothing is recorded or transferred.
    """
    db = _db()
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    try:
        rows = agency_summary(db, freelancer_id, as_of=as_of,
                              currency=currency)
        totals = agency_summary_totals(db, freelancer_id, as_of=as_of,
                                       currency=currency)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    csv_text = agency_summary_csv(rows, totals) if csv_path else None
    db.close()
    if not rows and not (currency or "").strip():
        click.echo("no freelancers on the roster")
        return
    if not rows and csv_path != "-":
        click.echo("no freelancers found")
        if csv_path:
            Path(csv_path).write_text(csv_text, encoding="utf-8")
            click.echo(f"wrote agency summary CSV: {csv_path} "
                       f"(0 rows)")
        return
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    ordered: list[int] = []
    by_freelancer: dict[int, list[dict]] = {}
    for r in rows:
        if r["freelancer_id"] not in by_freelancer:
            by_freelancer[r["freelancer_id"]] = []
            ordered.append(r["freelancer_id"])
        by_freelancer[r["freelancer_id"]].append(r)
    for fid in ordered:
        first = by_freelancer[fid][0]
        split = first["split_pct"]
        split_txt = (f"split: {_fmt_split(split)}" if split is not None
                     else "no split set")
        click.echo(f"#{fid:>3}  {first['freelancer_name']}  ({split_txt})")
        for r in by_freelancer[fid]:
            if not r["currency"]:
                click.echo("      no billable invoices")
                continue
            line = (f"      {r['currency']}  billed "
                    f"{r['invoiced_cents'] / 100:>12,.2f}  collected "
                    f"{r['collected_cents'] / 100:>12,.2f}  outstanding "
                    f"{r['outstanding_cents'] / 100:>12,.2f}  paid out "
                    f"{r['paid_out_cents'] / 100:>12,.2f}  still owed "
                    f"{r['still_owed_cents'] / 100:>12,.2f}")
            if r["suggested_cents"] is not None:
                line += (f"  suggested "
                         f"{r['suggested_cents'] / 100:>12,.2f}")
            status = r["payout_status"]
            if status == "overdue":
                line += (f"  payout overdue "
                         f"(missed {r['missed_payout_date']})")
            elif status == "due":
                line += (f"  payout due "
                         f"(next payout {r['next_payout_date']})")
            elif status == "upcoming":
                line += (f"  payout upcoming "
                         f"(next payout {r['next_payout_date']})")
            elif status == "settled":
                line += "  payout settled"
            else:  # "no schedule"
                line += "  payout no schedule"
            click.echo(line)
    click.echo("TOTALS")
    for cur in sorted(totals):
        t = totals[cur]
        line = (f"      {cur}  billed {t['invoiced_cents'] / 100:>12,.2f}  "
                f"collected {t['collected_cents'] / 100:>12,.2f}  "
                f"outstanding {t['outstanding_cents'] / 100:>12,.2f}  "
                f"paid out {t['paid_out_cents'] / 100:>12,.2f}  still owed "
                f"{t['still_owed_cents'] / 100:>12,.2f}")
        if t["has_suggested"]:
            line += f"  suggested {t['suggested_cents'] / 100:>12,.2f}"
        status = t["payout_status"]
        n = t["payout_freelancers"]
        noun = "freelancer" if n == 1 else "freelancers"
        if status == "overdue":
            line += (f"  payout overdue ({n} {noun}, "
                     f"missed {t['missed_payout_date']})")
        elif status == "due":
            line += (f"  payout due ({n} {noun}, "
                     f"next payout {t['next_payout_date']})")
        elif status == "upcoming":
            line += (f"  payout upcoming ({n} {noun}, "
                     f"next payout {t['next_payout_date']})")
        elif status == "settled":
            line += "  payout settled"
        elif status == "no schedule":
            line += "  payout no schedule"
        # None (mixed settled + no schedule): no single status, so
        # no timing phrase rather than a misleading one.
        click.echo(line)
    if csv_path:
        click.echo(f"wrote agency summary CSV: {csv_path} "
                   f"({len(rows) + len(totals)} rows)")


# -- project --------------------------------------------------------------
@cli.group()
def project():
    """Manage projects (contract + terms)."""


@project.command("create")
@click.option("--client", "client_name", required=True,
              help="Client name (must already exist)")
@click.option("--title", required=True, help="Project title")
@click.option("--amount", required=True,
              help="Total project amount in currency units, e.g. 2000")
@click.option("--currency", default="USD")
@click.option("--deposit-pct", type=float, default=50.0)
@click.option("--late-fee-pct", type=float, default=1.5)
@click.option("--late-fee-grace-days", type=int, default=15)
@click.option("--ack", is_flag=True, default=False,
              help="Record the contract as acknowledged by the client")
def project_create(client_name, title, amount, currency, deposit_pct,
                   late_fee_pct, late_fee_grace_days, ack):
    """Create a project and generate its contract (with late-fee clause)."""
    db = _db()
    clients = [c for c in db.list_clients() if c["name"] == client_name]
    if not clients:
        db.close()
        raise click.ClickException(
            f'no client named "{client_name}" — add them first '
            f"with `invoiceguard client add`"
        )
    client = clients[0]
    amount_cents = _amount_to_cents(amount)
    _validate_percent("--deposit-pct", deposit_pct)
    _validate_percent("--late-fee-pct", late_fee_pct)
    if late_fee_grace_days < 0:
        raise click.ClickException(
            f"--late-fee-grace-days must be 0 or more "
            f"(got {late_fee_grace_days})")
    contract = render_contract(
        client["name"], client["email"], title, amount_cents, currency,
        deposit_pct, late_fee_pct, late_fee_grace_days,
    )
    pid = db.add_project(
        client["id"], title, amount_cents, currency, deposit_pct,
        late_fee_pct, late_fee_grace_days, contract,
    )
    if ack:
        db.ack_contract(pid)
    db.close()
    click.echo(f"project #{pid}: {title}")
    click.echo(f"  client: {client['name']}")
    click.echo(f"  amount: {money(amount_cents, currency)} "
               f"(deposit {deposit_pct}% = "
               f"{money(pct_of_cents(amount_cents, deposit_pct), currency)})")
    click.echo(f"  late fee: {late_fee_pct}%/mo after {late_fee_grace_days} days grace")
    click.echo(f"  contract acknowledged: {'yes' if ack else 'no — run `invoiceguard project ack ' + str(pid) + '` after the client accepts'}")
    click.echo("  --- contract preview ---")
    click.echo(contract)


@project.command("list")
@click.option("--client", "client_id", type=int, default=None,
              help="Only show projects for client ID")
@click.option("--ack/--no-ack", "contract_ack", default=None,
              help="Only show projects whose contract is "
                   "acknowledged (--ack) or not yet (--no-ack)")
@click.option("--currency", default=None, metavar="CODE",
              help="Only show projects in this currency code "
                   "(case-insensitive)")
@click.option("--signed/--unsigned", "signed", default=None,
              help="Only show projects with a recorded e-signature "
                   "(--signed) or without one (--unsigned; a pending "
                   "signing link and an acked-but-unsigned contract "
                   "count as unsigned)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the list as CSV to PATH "
                   "('-' prints the CSV instead of the text list)")
def project_list(client_id, contract_ack, currency, signed, csv_path):
    """List projects.

    `--client`, `--ack` / `--no-ack`, `--currency` and
    `--signed` / `--unsigned` restrict the list and combine (AND);
    the currency code is case-insensitive (surrounding space
    ignored, a blank code is no restriction), `--unsigned` matches
    projects with no recorded e-signature (a pending signing link
    or an acknowledged-but-unsigned contract counts as unsigned,
    exactly as `project sign-status` sees it), an unknown client
    id is a clean error, and an empty result prints
    `no projects found` instead of silence.

    The `--csv` export writes exactly the listed rows as a
    spreadsheet: one row per project, in the same id order the
    text lines print them, with the same columns the text lines
    print (project id, title, client, amount, currency, contract
    acknowledgment). An empty list exports a header-only CSV.
    Read-only.
    """
    db = _db()
    if client_id is not None and not db.get_client(client_id):
        db.close()
        raise click.ClickException(f"no client #{client_id}")
    rows = db.list_projects(client_id=client_id,
                            contract_ack=contract_ack,
                            currency=currency, signed=signed)
    csv_text = project_list_csv(rows) if csv_path else None
    db.close()
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    if not rows:
        click.echo("no projects found")
    for r in rows:
        ack = "ack" if r["contract_ack"] else "no-ack"
        click.echo(f"#{r['id']:>3}  {r['title']:<35} {r['client_name']:<20} "
                   f"{money(r['amount_cents'], r['currency']):>12} [{ack}]")
    if csv_path:
        click.echo(f"wrote project list CSV: {csv_path} "
                   f"({len(rows)} rows)")


@project.command("show")
@click.argument("project_id", type=int)
@click.option("--as-of", "as_of", default=None,
              help="Project days overdue and late fees as of "
                   "YYYY-MM-DD (default: today)")
def project_show(project_id, as_of):
    """Show one project in full, without opening the dashboard.

    Client, project value with the deposit split, late-fee terms,
    contract acknowledgment and e-signature state (signed by whom
    and when, awaiting signature, or no request — the signing link
    itself stays with `project sign-status`), per-currency billed /
    collected / outstanding totals with accrued late fees and total
    due (billable invoices only — drafts and voids excluded,
    currencies never mixed), how much of the project value is not
    yet billed, then every invoice on the project with its
    attributed freelancer. `--as-of` projects the days-overdue and
    late-fee figures to that day; an invalid date and an unknown
    project are clean errors. Read-only.
    """
    if as_of:
        try:
            date.fromisoformat(as_of[:10])
        except ValueError:
            raise click.ClickException(
                f"bad --as-of date {as_of!r} \u2014 use YYYY-MM-DD")
    db = _db()
    try:
        summary = project_summary(db, project_id, as_of=as_of)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    db.close()
    proj = summary["project"]
    cur = proj["currency"]
    click.echo(f"project #{proj['id']}: {proj['title']}")
    client = summary["client"]
    if client:
        contact = client["email"] or "(no email)"
        click.echo(f"  client:  {client['name']} <{contact}>")
    click.echo(
        f"  value:   {money(proj['amount_cents'], cur)} "
        f"(deposit {proj['deposit_pct']:g}% = "
        f"{money(pct_of_cents(proj['amount_cents'], proj['deposit_pct']), cur)})")
    click.echo(f"  late fee: {proj['late_fee_pct']:g}%/mo after "
               f"{proj['late_fee_grace_days']} days grace")
    if proj["contract_ack"]:
        ack = "acknowledged"
        if proj["contract_ack_at"]:
            ack += f" ({proj['contract_ack_at'][:10]})"
    else:
        ack = "not acknowledged"
    sig = summary["signature"]
    if sig and sig["status"] == "signed":
        sign = f"signed by {sig['signer_name']}"
        if sig["signed_at"]:
            sign += f" ({sig['signed_at'][:10]})"
    elif sig:
        sign = "awaiting signature"
    else:
        sign = "no signature request"
    click.echo(f"  contract: {ack}; signature: {sign}")
    if summary["currencies"]:
        for r in summary["currencies"]:
            c = r["currency"]
            click.echo(
                f"  {c}: billed {money(r['billed_cents'], c)}, "
                f"collected {money(r['collected_cents'], c)}, "
                f"outstanding {money(r['outstanding_cents'], c)} "
                f"({r['invoice_count']} invoice"
                f"{'s' if r['invoice_count'] != 1 else ''}, "
                f"{r['open_count']} open, "
                f"{r['overdue_count']} overdue), "
                f"late fees {money(r['fees_cents'], c)} accrued "
                f"as of {summary['as_of']}, "
                f"total due {money(r['total_due_cents'], c)}")
    else:
        click.echo("  (no billable invoices)")
    unbilled = summary["unbilled_cents"]
    if unbilled >= 0:
        click.echo(f"  not yet billed: {money(unbilled, cur)}")
    else:
        click.echo(f"  billed past project value by "
                   f"{money(-unbilled, cur)}")
    click.echo("  invoices:")
    if summary["invoices"]:
        for inv in summary["invoices"]:
            c = inv["currency"]
            line = (f"    #{inv['id']} {inv['kind']} {inv['status']} "
                    f"{money(inv['amount_cents'], c)} "
                    f"collected {money(inv['paid_cents'], c)} "
                    f"outstanding "
                    f"{money(inv['outstanding_cents'], c)} "
                    f"due {inv['due_date'][:10] if inv['due_date'] else '-'}")
            if inv["days_overdue"] is not None \
                    and inv["days_overdue"] > 0:
                d = inv["days_overdue"]
                line += f" ({d} day{'s' if d != 1 else ''} overdue)"
            if inv["freelancer_name"]:
                line += f"  freelancer: {inv['freelancer_name']}"
            click.echo(line)
    else:
        click.echo("    none")


@project.command("ack")
@click.argument("project_id", type=int)
def project_ack(project_id):
    """Record client acknowledgment of the contract (paid deposit link)."""
    db = _db()
    if not db.get_project(project_id):
        db.close()
        raise click.ClickException(f"no project #{project_id}")
    db.ack_contract(project_id)
    db.close()
    click.echo(f"project #{project_id}: contract acknowledged at "
               f"{datetime.now(timezone.utc).isoformat()}")


@project.command("sign-request")
@click.argument("project_id", type=int)
def project_sign_request(project_id):
    """Create a one-time e-signature link for the project's contract.

    Prints a /sign/<token> URL — send it to the client while
    `invoiceguard dashboard` is running. The client reads the contract,
    types their name and draws a signature; the signed text is hashed
    (SHA-256) and stored as tamper evidence. Re-running for the same
    project returns the existing pending link.
    """
    db = _db()
    if not db.get_project(project_id):
        db.close()
        raise click.ClickException(f"no project #{project_id}")
    token = db.create_signature_request(project_id)
    db.close()
    click.echo(f"project #{project_id}: signature request created")
    click.echo(f"  signing link: http://127.0.0.1:8000/sign/{token}")
    click.echo("  (works while `invoiceguard dashboard` is running; "
               "single-use, expires when signed)")


@project.command("sign-status")
@click.argument("project_id", type=int)
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the status as CSV to PATH "
                   "('-' prints the CSV instead of the text view)")
def project_sign_status(project_id, csv_path):
    """Show the acknowledgment + e-signature status of a contract.

    Two tracks lead to an acknowledged contract (see contracts.py):
    the deposit-link acknowledgment (`project ack` / `project create
    --ack`, or paying the deposit) and the formal e-signature. This
    command reports both — before 0.8.4 it looked only at the
    signature track, so an already-acknowledged project misleadingly
    reported "awaiting signature" with no mention of the ack.

    The `--csv` export writes the same status as a spreadsheet: one
    row with the same columns the text view prints (project id,
    title, client, status, signer, signed at, contract hash,
    acknowledgment with its date, and the signing link while a
    signature is still outstanding). Read-only.
    """
    db = _db()
    proj = db.get_project(project_id)
    if not proj:
        db.close()
        raise click.ClickException(f"no project #{project_id}")
    sig = db.get_signature_for_project(project_id)
    client = db.get_client(proj["client_id"])
    db.close()
    csv_text = (project_sign_status_csv(
        dict(proj), sig,
        client_name=client["name"] if client else None)
        if csv_path else None)
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    acked = bool(proj["contract_ack"])
    ack_at = proj["contract_ack_at"]
    if sig and sig["status"] == "signed":
        click.echo(f"project #{project_id}: SIGNED")
        click.echo(f"  signer:      {sig['signer_name']}")
        click.echo(f"  signed at:   {sig['signed_at']}")
        click.echo(f"  contract sha256: {sig['contract_hash']}")
    elif sig:
        click.echo(f"project #{project_id}: awaiting signature")
        click.echo(f"  signing link: http://127.0.0.1:8000/sign/{sig['token']}")
        if acked:
            click.echo(f"  contract acknowledged: yes — deposit-link "
                       f"acknowledgment ({ack_at}); the e-signature is "
                       f"still outstanding")
        else:
            click.echo("  contract acknowledged: no")
    elif acked:
        click.echo(f"project #{project_id}: acknowledged via deposit "
                   f"link ({ack_at}) — no e-signature requested yet; "
                   f"run `invoiceguard project sign-request "
                   f"{project_id}` for a formal e-signature")
    else:
        click.echo(f"project #{project_id}: no signature request yet — "
                   f"run `invoiceguard project sign-request {project_id}`")
    if csv_path:
        click.echo(f"wrote project sign-status CSV: {csv_path} (1 row)")


# -- invoice --------------------------------------------------------------
@cli.group()
def invoice():
    """Manage invoices (Stripe payment links)."""


@invoice.command("create")
@click.option("--project", "project_id", type=int, required=True)
@click.option("--kind", type=click.Choice(["deposit", "milestone", "final"]),
              required=True)
@click.option("--amount", default=None,
              help="Override amount in currency units (default: kind-based)")
@click.option("--due-days", type=int, default=7,
              help="Days until due (default 7)")
def invoice_create(project_id, kind, amount, due_days):
    """Create a Stripe payment link for a deposit/milestone/final invoice."""
    db = _db()
    proj = db.get_project(project_id)
    if not proj:
        db.close()
        raise click.ClickException(f"no project #{project_id}")

    if amount is None:
        deposit_cents = pct_of_cents(proj["amount_cents"], proj["deposit_pct"])
        if kind == "deposit":
            amount_cents = deposit_cents
        elif kind == "final":
            amount_cents = proj["amount_cents"] - deposit_cents
        else:  # milestone
            amount_cents = proj["amount_cents"]
    else:
        amount_cents = _amount_to_cents(amount)

    due = (datetime.now(timezone.utc).date()
           ).isoformat() if due_days <= 0 else default_due_date(due_days)
    iid = db.add_invoice(project_id, kind, amount_cents, proj["currency"],
                         status="draft", due_date=due)

    cfg = load_config()
    try:
        inv = db.invoice_full(iid)
        url, link_id = create_payment_link(inv, cfg.get("stripe_secret_key", ""))
    except Exception as e:
        # Roll the draft back: a failed create must not leave an orphan
        # draft invoice behind (before 0.8.4, N failed runs left N
        # drafts). delete_invoice only removes a payment-less draft,
        # so this is safe even if state changed in between. StripeError
        # (API failure) lands here too, not just ValueError (no key).
        db.delete_invoice(iid)
        db.close()
        raise click.ClickException(str(e))

    db.update_invoice(
        iid,
        status="sent",
        stripe_url=url,
        # The payment-LINK id (plink_...) lives in its own column since
        # v0.41.0: stripe_session_id holds checkout session ids (cs_...)
        # only, so the web webhook's session-id fallback lookup compares
        # like with like (before, it could never match a CLI invoice).
        stripe_link_id=link_id,
        sent_at=datetime.now(timezone.utc).isoformat(),
    )
    db.close()
    click.echo(f"invoice #{iid} ({kind}): {money(amount_cents, proj['currency'])}")
    click.echo(f"  pay link: {url}")
    click.echo(f"  due: {due}   status: sent")


@invoice.command("list")
@click.option("--as-of", "as_of", default=None,
              help="Project payout timing as of YYYY-MM-DD "
                   "(default: today)")
@click.option("--status", "status", default=None,
              type=click.Choice(["draft", "sent", "overdue",
                                 "partially-paid", "paid", "void"]),
              help="Only show invoices with this status")
@click.option("--client", "client_id", type=int, default=None,
              help="Only show invoices for client ID")
@click.option("--project", "project_id", type=int, default=None,
              help="Only show invoices on project ID")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only show invoices attributed to freelancer ID")
@click.option("--currency", default=None,
              help="Only show invoices in this currency code "
                   "(case-insensitive)")
@click.option("--kind", "kind", default=None,
              type=click.Choice(["deposit", "milestone", "final"]),
              help="Only show invoices of this kind")
@click.option("--assigned/--unassigned", "assigned", default=None,
              help="Only show invoices attributed to a freelancer "
                   "(--assigned) or to none (--unassigned; those "
                   "never enter earnings or a pay run)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the list as CSV to PATH "
                   "('-' prints the CSV instead of the text list)")
def invoice_list(as_of, status, client_id, project_id, freelancer_id,
                 currency, kind, assigned, csv_path):
    """List invoices.

    `--status`, `--client`, `--project`, `--freelancer`,
    `--currency` (case-insensitive code), `--kind`
    (`deposit` / `milestone` / `final`), and `--assigned` /
    `--unassigned` (attributed to a freelancer or to none)
    restrict the list and combine (AND); an unknown client,
    project, or freelancer id
    is a clean error, and an empty result prints
    `no invoices found` instead of silence.

    Each line also carries payout timing for the invoice's attributed
    freelancer, taken from the same `agency summary` rows (derived
    from the exact `payout due` / `overdue` rules as of `--as-of`,
    default today): due, overdue (with the missed run date),
    upcoming, settled, or no schedule — per currency, matching the
    invoice's own currency, so the book itself answers \"does this
    invoice's freelancer need paying now\" without cross-checking
    `payout due` and `payout overdue`. Unassigned invoices and
    freelancers with no billable invoices carry no timing phrase.
    An invalid `--as-of` is a clean error, not a traceback. The
    `--csv` export writes the same list as a spreadsheet: one row
    per invoice, in the same id order the text lines print them,
    with the same columns the text lines print (invoice id, kind,
    status, amount, currency, project, freelancer, due date) plus
    the same timing in trailing `payout_status` / `payout_date`
    columns. An empty list exports a header-only CSV. Read-only.
    """
    if as_of:
        try:
            date.fromisoformat(as_of[:10])
        except ValueError:
            raise click.ClickException(
                f"bad --as-of date {as_of!r} — use YYYY-MM-DD")
    db = _db()
    if client_id is not None and not db.get_client(client_id):
        db.close()
        raise click.ClickException(f"no client #{client_id}")
    if project_id is not None and not db.get_project(project_id):
        db.close()
        raise click.ClickException(f"no project #{project_id}")
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    rows = db.list_invoices(status=status, client_id=client_id,
                            project_id=project_id,
                            freelancer_id=freelancer_id,
                            currency=currency, kind=kind,
                            assigned=assigned)
    try:
        # Per-(freelancer, currency) timing from the same agency
        # summary rows the report joins onto its rows — each invoice
        # takes its own freelancer's status in its own currency.
        timing = {(r["freelancer_id"], r["currency"]): r
                  for r in agency_summary(db, as_of=as_of)
                  if r["currency"]}
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    csv_text = invoice_list_csv(rows, timing) if csv_path else None
    db.close()
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    if not rows:
        click.echo("no invoices found")
    for r in rows:
        fl = f" [{r['freelancer_name']}]" if r["freelancer_name"] else ""
        # Same per-currency timing the invoice report joins onto its
        # rows: the "unassigned" invoice has no freelancer id, and a
        # freelancer with no billable invoices has no timing entry —
        # both print no phrase rather than a misleading one.
        timing_txt = ""
        fid = r["freelancer_id"]
        if fid is not None:
            t = timing.get((fid, r["currency"]), {})
            status = t.get("payout_status")
            if status == "overdue":
                timing_txt = (f"  payout overdue "
                              f"(missed {t['missed_payout_date']})")
            elif status == "due":
                timing_txt = (f"  payout due "
                              f"(next payout {t['next_payout_date']})")
            elif status == "upcoming":
                timing_txt = (f"  payout upcoming "
                              f"(next payout {t['next_payout_date']})")
            elif status == "settled":
                timing_txt = "  payout settled"
            elif status == "no schedule":
                timing_txt = "  payout no schedule"
        click.echo(f"#{r['id']:>3}  {r['kind']:<9} {r['status']:<14} "
                   f"{money(r['amount_cents'], r['currency']):>12}  "
                   f"{r['project_title']:<30}{fl} due {r['due_date'] or '-'}"
                   + timing_txt)
    if csv_path:
        click.echo(f"wrote invoice list CSV: {csv_path} "
                   f"({len(rows)} rows)")


@invoice.command("show")
@click.argument("invoice_id", type=int)
@click.option("--as-of", "as_of", default=None,
              help="Project days overdue, late fees, and payout "
                   "timing as of YYYY-MM-DD (default: today)")
def invoice_show(invoice_id, as_of):
    """Show one invoice in full, without opening the dashboard.

    The CLI mirror of the dashboard detail page: client, project,
    freelancer (with the same per-currency payout timing
    `invoice list` appends, from the same `agency summary` rows),
    amount / paid / outstanding from the payment ledger, due date
    with days overdue, accrued late fees and total due under
    contract \u00a73, the payment ledger oldest first, and the
    escalation + SMS/WhatsApp reminder history. `--as-of` projects
    the days-overdue, late-fee, and payout-timing figures to that
    day; an invalid date is a clean error, not a traceback.
    Read-only.
    """
    if as_of:
        try:
            date.fromisoformat(as_of[:10])
        except ValueError:
            raise click.ClickException(
                f"bad --as-of date {as_of!r} \u2014 use YYYY-MM-DD")
    db = _db()
    full = db.invoice_full(invoice_id)
    if not full:
        db.close()
        raise click.ClickException(f"no invoice #{invoice_id}")
    events = db.dunning_events(invoice_id)
    messages = db.messages(invoice_id)
    timing = {}
    if full["freelancer_id"] is not None:
        try:
            timing = {(r["freelancer_id"], r["currency"]): r
                      for r in agency_summary(db, as_of=as_of)
                      if r["currency"]}
        except ValueError as e:
            db.close()
            raise click.ClickException(str(e))
    db.close()
    effective_as_of = as_of[:10] if as_of else date.today().isoformat()
    as_of_date = date.fromisoformat(effective_as_of)
    cur = full["currency"]
    summary = late_fee_summary(full, as_of=as_of)

    click.echo(f"invoice #{invoice_id} ({full['kind']}) "
               f"\u2014 {full['status']}")
    client = full["client_name"]
    if full["client_email"]:
        client += f" <{full['client_email']}>"
    click.echo(f"  client:      {client}")
    click.echo(f"  project:     {full['project_title']}")
    if full["freelancer_name"]:
        timing_txt = ""
        t = timing.get((full["freelancer_id"], cur), {})
        status = t.get("payout_status")
        if status == "overdue":
            timing_txt = (f"  payout overdue "
                          f"(missed {t['missed_payout_date']})")
        elif status == "due":
            timing_txt = (f"  payout due "
                          f"(next payout {t['next_payout_date']})")
        elif status == "upcoming":
            timing_txt = (f"  payout upcoming "
                          f"(next payout {t['next_payout_date']})")
        elif status == "settled":
            timing_txt = "  payout settled"
        elif status == "no schedule":
            timing_txt = "  payout no schedule"
        click.echo(f"  freelancer:  {full['freelancer_name']}"
                   + timing_txt)
    else:
        click.echo("  freelancer:  unassigned")
    click.echo(f"  amount:      {money(full['amount_cents'], cur)}")
    click.echo(f"  paid:        {money(full['paid_cents'], cur)}")
    click.echo(f"  outstanding: "
               f"{money(full['outstanding_cents'], cur)}")
    due_txt = full["due_date"] or "\u2014"
    if full["due_date"]:
        due = date.fromisoformat(full["due_date"][:10])
        if (full["status"] in ("sent", "overdue", "partially-paid")
                and full["outstanding_cents"] > 0):
            delta = (as_of_date - due).days
            if delta > 0:
                due_txt += (f" ({delta} day{'s' if delta != 1 else ''} "
                            f"overdue as of {effective_as_of})")
            elif delta == 0:
                due_txt += f" (due today, {effective_as_of})"
            else:
                due_txt += (f" (due in {-delta} "
                            f"day{'s' if delta != -1 else ''} "
                            f"as of {effective_as_of})")
        elif (full["status"] == "paid" and full["paid_at"]
              and date.fromisoformat(full["paid_at"][:10]) > due):
            due_txt += " (paid late)"
    click.echo(f"  due:         {due_txt}")
    if full["sent_at"]:
        click.echo(f"  sent:        {full['sent_at'][:10]}")
    if full["paid_at"]:
        click.echo(f"  paid in full: {full['paid_at'][:10]}")
    click.echo(f"  contract:    "
               f"{'acknowledged' if full['contract_ack'] else 'not acknowledged'}")
    if full["stripe_url"]:
        click.echo(f"  pay link:    {full['stripe_url']}")
    click.echo(f"  late fees:   {money(summary['fees_cents'], cur)} "
               f"accrued as of {effective_as_of} "
               f"(total due {money(summary['total_cents'], cur)})")
    click.echo("  payments:")
    if full["payments"]:
        for pay in full["payments"]:
            line = (f"    {pay['paid_at'][:10]}  "
                    f"{money(pay['amount_cents'], cur)}  "
                    f"{pay['method']}")
            if pay["note"]:
                line += f"  {pay['note']}"
            click.echo(line)
    else:
        click.echo("    none recorded")
    stage_labels = {"day1": "Day 1", "day7": "Day 7",
                    "day15": "Day 15", "manual": "Manual"}
    click.echo("  escalation:")
    if events:
        for e in events:
            label = stage_labels.get(e["stage"], e["stage"])
            click.echo(f"    {label} notice sent {e['sent_at'][:10]}")
    else:
        click.echo("    none sent")
    if messages:
        click.echo("  reminders:")
        for m in messages:
            channel = {"sms": "SMS",
                       "whatsapp": "WhatsApp"}.get(m["channel"],
                                                    m["channel"])
            label = stage_labels.get(m["stage"], m["stage"])
            click.echo(f"    {channel} reminder \u2014 {label} "
                       f"sent {m['sent_at'][:10]} to {m['to_addr']}")


@invoice.command("assign")
@click.argument("invoice_id", type=int)
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Freelancer ID to attribute the invoice to")
@click.option("--none", "clear", is_flag=True, default=False,
              help="Clear the freelancer attribution")
def invoice_assign(invoice_id, freelancer_id, clear):
    """Attribute an invoice to a freelancer (agency bookkeeping).

    Attribution never changes dunning, payments, or invoice status —
    it only records whose work the invoice belongs to, so reports can
    break receivables down per freelancer.
    """
    if clear and freelancer_id is not None:
        raise click.ClickException(
            "--freelancer and --none are mutually exclusive")
    if not clear and freelancer_id is None:
        raise click.ClickException(
            "pass --freelancer ID to attribute, or --none to clear")
    db = _db()
    try:
        db.assign_invoice_freelancer(
            invoice_id, None if clear else freelancer_id)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    db.close()
    if clear:
        click.echo(f"invoice #{invoice_id}: freelancer attribution cleared")
    else:
        click.echo(f"invoice #{invoice_id}: attributed to "
                   f"freelancer #{freelancer_id}")


@invoice.command("record-payment")
@click.argument("invoice_id", type=int)
@click.option("--amount", required=True,
              help="Payment amount in currency units (e.g. 250.00)")
@click.option("--note", default=None,
              help="Optional note (check number, bank reference, ...)")
@click.option("--method", default="manual", show_default=True,
              help="Payment method label (manual, bank, stripe, ...)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the recorded payment as one CSV row to "
                   "PATH ('-' prints the CSV instead of the text line)")
def invoice_record_payment(invoice_id, amount, note, method, csv_path):
    """Record a (partial) payment against an invoice.

    A payment that clears the outstanding balance marks the invoice paid;
    otherwise the invoice becomes 'partially-paid' and dunning continues
    against the remaining balance. `--csv PATH` also writes the
    recorded payment as a spreadsheet: one row with the payment id,
    the invoice, the client, the currency, the amount, the paid
    date, the method, the note, the status the payment left behind,
    and the outstanding balance after it — the audit artifact of
    the manual payment, like `payout record --csv` is for money
    going out. `-` prints the CSV instead of the text line. A
    refused payment (unknown invoice, overpaying the outstanding
    balance, void or already-paid invoice) writes no file, exactly
    like the text run records nothing.
    """
    db = _db()
    inv = db.get_invoice(invoice_id)
    if not inv:
        db.close()
        raise click.ClickException(f"no invoice #{invoice_id}")
    cents = _amount_to_cents(amount)
    try:
        res = db.record_payment(invoice_id, cents, method=method, note=note)
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    csv_text = (_recorded_payment_csv_text(db, inv, res)
                if csv_path else None)
    db.close()
    if csv_path and _csv_stdout(csv_path, csv_text):
        return
    if res["status"] == "paid":
        click.echo(f"invoice #{invoice_id}: recorded "
                   f"{money(cents, inv['currency'])} — paid in full")
    else:
        click.echo(f"invoice #{invoice_id}: recorded "
                   f"{money(cents, inv['currency'])} — "
                   f"{money(res['outstanding_cents'], inv['currency'])} "
                   f"still outstanding")
    if csv_path:
        click.echo(f"wrote invoice record-payment CSV: {csv_path} "
                   f"(1 row)")


@invoice.command("mark-paid")
@click.argument("invoice_id", type=int)
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the recorded payment as one CSV row to "
                   "PATH ('-' prints the CSV instead of the text line)")
def invoice_mark_paid(invoice_id, csv_path):
    """Manually mark an invoice as paid (records the full outstanding
    balance in the payment ledger).

    `--csv PATH` also writes the recorded payment as a spreadsheet:
    the same one-row audit artifact `invoice record-payment --csv`
    writes, with the status `paid` and an outstanding balance of
    zero. `-` prints the CSV instead of the text line. A refused
    run (unknown, void, or already-paid invoice) writes no file.
    """
    db = _db()
    inv = db.get_invoice(invoice_id)
    if not inv:
        db.close()
        raise click.ClickException(f"no invoice #{invoice_id}")
    try:
        res = db.record_payment(invoice_id,
                               db.outstanding_cents(invoice_id),
                               method="manual")
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    csv_text = (_recorded_payment_csv_text(db, inv, res)
                if csv_path else None)
    db.close()
    if csv_path and _csv_stdout(csv_path, csv_text):
        return
    click.echo(f"invoice #{invoice_id} marked paid "
               f"({money(res['paid_cents'], inv['currency'])})")
    if csv_path:
        click.echo(f"wrote invoice mark-paid CSV: {csv_path} (1 row)")


@invoice.command("void")
@click.argument("invoice_id", type=int)
def invoice_void(invoice_id):
    """Void an invoice. Paid invoices cannot be voided."""
    db = _db()
    inv = db.get_invoice(invoice_id)
    if not inv:
        db.close()
        raise click.ClickException(f"no invoice #{invoice_id}")
    if inv["status"] == "paid":
        db.close()
        raise click.ClickException(
            f"invoice #{invoice_id} is already paid — a paid invoice "
            f"cannot be voided (its payments are recorded in the "
            f"ledger; refund through Stripe instead)")
    if inv["status"] == "void":
        db.close()
        raise click.ClickException(f"invoice #{invoice_id} is already void")
    db.update_invoice(invoice_id, status="void")
    db.close()
    click.echo(f"invoice #{invoice_id} voided")


@invoice.command("late-fees")
@click.argument("invoice_id", type=int)
@click.option("--as-of", "as_of", default=None,
              help="Accrual date as YYYY-MM-DD (default: today)")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the accrual as CSV to PATH "
                   "('-' prints the CSV instead of the text view)")
def invoice_late_fees(invoice_id, as_of, csv_path):
    """Show accrued late fees for an invoice (contract §3).

    Fees accrue at the project's monthly rate, compounding monthly,
    starting the day after the grace period ends: one fee per full
    monthly period elapsed since accrual started.

    The `--csv` export writes the same accrual as a spreadsheet: one
    row with the same columns the text view prints (invoice id,
    client, project, currency, due date, rate, grace days, accrual
    start, as-of date, outstanding, months billed, accrued fees, and
    total due). Read-only.
    """
    db = _db()
    full = db.invoice_full(invoice_id)
    db.close()
    if not full:
        raise click.ClickException(f"no invoice #{invoice_id}")
    if as_of:
        try:
            date.fromisoformat(as_of[:10])
        except ValueError:
            raise click.ClickException(
                f"bad --as-of date {as_of!r} — use YYYY-MM-DD")
    summary = late_fee_summary(full, as_of=as_of)
    effective_as_of = as_of[:10] if as_of else date.today().isoformat()
    csv_text = (late_fees_csv(full, summary, as_of=effective_as_of)
                if csv_path else None)
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    cur = full["currency"]
    click.echo(f"invoice #{invoice_id}: late-fee accrual "
               f"(as of {effective_as_of})")
    click.echo(f"  due date:      {full['due_date'] or '— (no due date: no fees accrue)'}")
    click.echo(f"  rate:          {full['late_fee_pct']}%/month, compounding monthly")
    click.echo(f"  grace:         {full['late_fee_grace_days']} days"
               + (f" → fees accrue from {summary['accrual_start']}"
                  if summary["accrual_start"] else ""))
    click.echo(f"  outstanding:   {money(full['outstanding_cents'], cur)}")
    click.echo(f"  months billed: {summary['months']}")
    click.echo(f"  accrued fees:  {money(summary['fees_cents'], cur)}")
    click.echo(f"  total due:     {money(summary['total_cents'], cur)}")
    if csv_path:
        click.echo(f"wrote invoice late-fees CSV: {csv_path} (1 row)")


@invoice.command("notify")
@click.argument("invoice_id", type=int)
@click.option("--channel", type=click.Choice(["sms", "whatsapp"]),
              default=None,
              help="Channel (default: messaging.channel from config)")
@click.option("--dry-run", is_flag=True, default=False,
              help="Render and print the message without sending it")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the reminder as one CSV row to PATH "
                   "('-' prints the CSV instead of the text lines)")
def invoice_notify(invoice_id, channel, dry_run, csv_path):
    """Send an SMS/WhatsApp payment reminder for one invoice, now.

    Uses the same message text as the automatic day-15 escalation.
    With --dry-run it only prints the rendered message (works even
    without Twilio credentials, as long as the client has a phone).
    """
    db = _db()
    full = db.invoice_full(invoice_id)
    if not full:
        db.close()
        raise click.ClickException(f"no invoice #{invoice_id}")
    phone = normalize_phone(full.get("client_phone"))
    if not phone:
        db.close()
        raise click.ClickException(
            f"client for invoice #{invoice_id} has no valid phone number — "
            f"add one with `invoiceguard client set-phone`")
    late = late_fee_summary(full)
    context = {
        "client_name": full["client_name"],
        "project_title": full["project_title"],
        "outstanding": money(full["outstanding_cents"], full["currency"]),
        "days_overdue": max(
            0, (date.today() - date.fromisoformat(full["due_date"])).days
        ) if full["due_date"] else 0,
        "due_date": full["due_date"] or "—",
        "total_with_late_fees": money(late["total_cents"], full["currency"]),
        "pay_url": full["stripe_url"] or "(no payment link yet)",
    }
    body = render_message(context)
    cfg = load_config()
    msg_cfg = messaging_from_config(cfg)
    ch = channel or message_channel(msg_cfg)
    if dry_run:
        csv_text = (notify_csv(invoice_id, full["client_name"], ch,
                               phone, dry_run=True)
                    if csv_path else None)
        db.close()
        if csv_path and _csv_stdout(csv_path, csv_text):
            return
        click.echo(f"[dry-run] would send {ch} to {phone}:")
        click.echo(f"  {body}")
        if csv_path:
            click.echo(f"wrote invoice notify CSV: {csv_path} (1 row)")
        return
    if not messaging_configured(msg_cfg):
        db.close()
        raise click.ClickException(
            "messaging is not configured — set messaging.account_sid / "
            "auth_token / from_number in the config (or the "
            "INVOICEGUARD_TWILIO_* env vars). Tip: --dry-run previews "
            "the message without credentials.")
    try:
        reply = send_message(msg_cfg, phone, body, channel=ch)
    except (ValueError, RuntimeError) as e:
        db.close()
        raise click.ClickException(str(e))
    db.record_message(invoice_id, ch, "manual", phone,
                      provider_sid=reply.get("sid"))
    csv_text = (notify_csv(invoice_id, full["client_name"], ch, phone,
                           provider_sid=reply.get("sid"))
                if csv_path else None)
    db.close()
    if csv_path and _csv_stdout(csv_path, csv_text):
        return
    click.echo(f"sent {ch} to {phone} (invoice #{invoice_id})")
    if csv_path:
        click.echo(f"wrote invoice notify CSV: {csv_path} (1 row)")


@invoice.command("report")
@click.option("--as-of", "as_of", default=None,
              help="Report date as YYYY-MM-DD (default: today)")
@click.option("--freelancer", "freelancer_id", type=int, default=None,
              help="Only include invoices attributed to freelancer ID")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write one CSV row per open invoice to PATH "
                   "('-' prints the CSV instead of the text report)")
@click.option("--payments-csv", "payments_csv_path", default=None,
              metavar="PATH",
              help="Also write the full payment ledger as CSV to PATH "
                   "('-' prints it instead of the text report)")
@click.option("--summary-csv", "summary_csv_path", default=None,
              metavar="PATH",
              help="Also write the report aggregates (aging buckets, "
                   "per-client and per-freelancer totals) as CSV to PATH "
                   "('-' prints it instead of the text report)")
def invoice_report(as_of, freelancer_id, csv_path, payments_csv_path,
                   summary_csv_path):
    """Read-only receivables report: who owes what, and how late.

    Aging buckets, per-client and per-freelancer totals, and accrued
    late fees over open invoices (sent / overdue / partially-paid with
    a balance), using the same outstanding-balance definition as the
    dashboard. Each "by freelancer" line also carries payout timing,
    taken from the same `agency summary` rows (derived from the exact
    `payout due` / `overdue` rules as of `--as-of`, default today):
    due, overdue (with the missed run date), upcoming, settled, or no
    schedule — per currency, matching the row's own currency, so the
    report answers "who do we owe, and when" alongside "who owes us".
    The "unassigned" line carries no timing phrase. The `--csv` and
    `--payments-csv` exports carry the same timing on each row
    (`payout_status` / `payout_date` columns, joined through the
    invoice's attribution and currency). The `--summary-csv` export
    carries the report's aggregates instead of its rows: one row per
    aging bucket (including zero-count buckets) plus the totals line,
    then one row per client and one per freelancer, with the same
    payout timing on the by-freelancer rows. Never sends
    anything and never changes invoice state.
    """
    if sum(p == "-" for p in
           (csv_path, payments_csv_path, summary_csv_path)) > 1:
        raise click.ClickException(
            "only one CSV can be printed to stdout — "
            "give the others a file path")
    if as_of:
        try:
            date.fromisoformat(as_of[:10])
        except ValueError:
            raise click.ClickException(
                f"bad --as-of date {as_of!r} — use YYYY-MM-DD")
    db = _db()
    if freelancer_id is not None and not db.get_freelancer(freelancer_id):
        db.close()
        raise click.ClickException(f"no freelancer #{freelancer_id}")
    report = receivables_report(db, as_of=as_of, freelancer_id=freelancer_id)
    try:
        # Per-(freelancer, currency) timing from the same agency
        # summary rows the summary itself prints — the by-freelancer
        # rows are per currency, so each line takes its own
        # currency's status, not the freelancer's rollup.
        timing = {(r["freelancer_id"], r["currency"]): r
                  for r in agency_summary(db, as_of=as_of)
                  if r["currency"]}
    except ValueError as e:
        db.close()
        raise click.ClickException(str(e))
    inv_csv = invoices_csv(report["rows"], timing=timing) if csv_path else None
    pay_csv = payments_csv(db, timing=timing) if payments_csv_path else None
    sum_csv = (invoice_report_summary_csv(report, timing=timing)
               if summary_csv_path else None)
    db.close()

    notes = []
    stdout_csv = None
    if csv_path == "-":
        stdout_csv = inv_csv
    elif csv_path:
        Path(csv_path).write_text(inv_csv, encoding="utf-8")
        notes.append(f"wrote invoice CSV: {csv_path} "
                     f"({len(report['rows'])} rows)")
    if payments_csv_path == "-":
        stdout_csv = pay_csv
    elif payments_csv_path:
        Path(payments_csv_path).write_text(pay_csv, encoding="utf-8")
        notes.append(f"wrote payments CSV: {payments_csv_path} "
                     f"({pay_csv.count(chr(10)) - 1} rows)")
    if summary_csv_path == "-":
        stdout_csv = sum_csv
    elif summary_csv_path:
        Path(summary_csv_path).write_text(sum_csv, encoding="utf-8")
        notes.append(f"wrote report summary CSV: {summary_csv_path} "
                     f"({sum_csv.count(chr(10)) - 1} rows)")
    if stdout_csv is not None:
        for n in notes:
            click.echo(n, err=True)
        click.echo(stdout_csv, nl=False)
        return

    rows = report["rows"]
    click.echo(f"receivables report (as of {report['as_of']})"
               + (f" — freelancer "
                  f"#{freelancer_id}"
                  if freelancer_id is not None else ""))
    if not rows:
        click.echo("  no open invoices — nothing outstanding")
    else:
        click.echo("")
        click.echo("aging — outstanding by days overdue:")
        multi = len(report["totals"]) > 1
        for cur in sorted(report["buckets"]):
            if multi:
                click.echo(f"  [{cur}]")
            for b in report["buckets"][cur]:
                click.echo(f"  {(b['label'] + ':'):<26} {b['count']:>3} "
                           f"invoice(s)  "
                           f"{money(b['outstanding_cents'], cur):>12}")
            t = report["totals"][cur]
            click.echo(f"  {'total:':<26} {t['count']:>3} invoice(s)  "
                       f"{money(t['outstanding_cents'], cur):>12}"
                       f"  (+ {money(t['fees_cents'], cur)} accrued late"
                       f" fees = {money(t['total_cents'], cur)} due)")
        click.echo("")
        click.echo("open invoices (oldest debt first):")
        for r in rows:
            if r["days_overdue"] is None:
                due = "no due date"
            elif r["days_overdue"] > 0:
                due = f"due {r['due_date']} ({r['days_overdue']}d overdue)"
            elif r["due_date"] > report["as_of"]:
                due = f"due {r['due_date']} (not yet due)"
            else:
                due = f"due {r['due_date']} (due today)"
            fees = (f" + {money(r['late_fees_cents'], r['currency'])} fees"
                    if r["late_fees_cents"] else "")
            click.echo(f"  #{r['id']:<4} {r['client_name']:<20} "
                       f"{r['project_title']:<28} {due:<30} "
                       f"{money(r['outstanding_cents'], r['currency']):>12}"
                       f" outstanding{fees}")
        click.echo("")
        click.echo("by client:")
        for c in report["by_client"]:
            click.echo(f"  {c['client_name']:<20} {c['count']} invoice(s)  "
                       f"{money(c['outstanding_cents'], c['currency'])}"
                       f" outstanding  "
                       f"({money(c['fees_cents'], c['currency'])} fees,"
                       f" {money(c['total_cents'], c['currency'])}"
                       f" total due)")
        if len(report["by_freelancer"]) > 1:
            click.echo("")
            click.echo("by freelancer:")
            for f in report["by_freelancer"]:
                # Same per-currency timing the agency summary lines
                # carry: each by-freelancer row is one freelancer in
                # one currency, so it takes that currency's status,
                # projected with --as-of. The "unassigned" group has
                # no freelancer id, and a freelancer with no billable
                # invoices has no timing entry — both print no phrase
                # rather than a misleading one.
                timing_txt = ""
                fid = f.get("freelancer_id")
                if fid is not None:
                    t = timing.get((fid, f["currency"]), {})
                    status = t.get("payout_status")
                    if status == "overdue":
                        timing_txt = (f"  payout overdue "
                                      f"(missed {t['missed_payout_date']})")
                    elif status == "due":
                        timing_txt = (f"  payout due "
                                      f"(next payout "
                                      f"{t['next_payout_date']})")
                    elif status == "upcoming":
                        timing_txt = (f"  payout upcoming "
                                      f"(next payout "
                                      f"{t['next_payout_date']})")
                    elif status == "settled":
                        timing_txt = "  payout settled"
                    elif status == "no schedule":
                        timing_txt = "  payout no schedule"
                click.echo(f"  {f['freelancer_name']:<20} {f['count']} invoice(s)  "
                           f"{money(f['outstanding_cents'], f['currency'])}"
                           f" outstanding  "
                           f"({money(f['fees_cents'], f['currency'])} fees,"
                           f" {money(f['total_cents'], f['currency'])}"
                           f" total due)"
                           + timing_txt)
    for n in notes:
        click.echo(n)


# -- dunning ---------------------------------------------------------------
@cli.command("check-due")
@click.option("--dry-run", is_flag=True, default=False,
              help="Preview what would be sent — sends nothing, "
                   "records nothing")
@click.option("--csv", "csv_path", default=None, metavar="PATH",
              help="Also write the run as a spreadsheet: one row per "
                   "result (sent / skipped / failed); \"-\" prints it "
                   "to stdout instead of the text lines")
def check_due_cmd(dry_run, csv_path):
    """Scan for overdue invoices and send the next dunning stage.

    With --dry-run, print what would be sent (same stages, same
    skips, same subjects) without sending any email or message and
    without recording anything — the stages go out on the next real
    run. A dry run needs no SMTP configuration, so it also previews
    the first run before SMTP is set up.

    The `--csv` export writes the same run as a spreadsheet: one row
    per result in the same order the text lines print them, with the
    invoice id, the stage (empty when the client has every stage
    disabled), the outcome (sent / would send / skipped / failed),
    the recipient and subject, the SMS/WhatsApp channel and phone
    when the day-15 escalation also went out, and the reason — the
    skip reason, the send failure, or a message-send failure — in the
    note column. It composes with `--dry-run`, so the preview is
    archivable exactly like the live run. `-` prints the CSV to
    stdout instead of the text lines; a file path writes the file and
    still prints the text lines with a `wrote check-due CSV` note.
    An empty run exports a header-only CSV.
    """
    db = _db()
    cfg = load_config()
    smtp_cfg = cfg.get("smtp") or {}
    if not dry_run and (not smtp_cfg.get("host")
                        or "example.com" in str(smtp_cfg.get("host"))):
        db.close()
        raise click.ClickException(
            "SMTP is not configured — set smtp.host etc. in "
            f"{config_path()} first."
        )
    msg_cfg = messaging_from_config(cfg)
    results = check_due(db, smtp_cfg, messaging_cfg=msg_cfg,
                        dry_run=dry_run)
    csv_text = check_due_csv(results, dry_run=dry_run) if csv_path else None
    db.close()
    if csv_path == "-":
        click.echo(csv_text, nl=False)
        return
    if csv_path:
        Path(csv_path).write_text(csv_text, encoding="utf-8")
    if not results:
        click.echo("nothing due — no emails sent" if not dry_run
                   else "nothing due — nothing would be sent")
    sendable = 0
    for r in results:
        if r.get("skipped"):
            click.echo(f"skipped {r['stage'] or 'dunning'} "
                       f"(invoice #{r['invoice_id']}): "
                       f"{r['skipped']}")
            continue
        if r.get("send_error"):
            click.echo(f"failed {r['stage']} (invoice #{r['invoice_id']}): "
                       f"{r['send_error']}")
            continue
        if dry_run:
            click.echo(f"would send {r['stage']} to {r['to']} "
                       f"(invoice #{r['invoice_id']})")
            if r.get("message_to"):
                click.echo(f"  + would send {r['message_channel']} message "
                           f"to {r['message_to']}")
            sendable += 1
            continue
        click.echo(f"sent {r['stage']} to {r['to']} "
                   f"(invoice #{r['invoice_id']})")
        if r.get("message_to"):
            click.echo(f"  + {r['message_channel']} message to "
                       f"{r['message_to']}")
        elif r.get("message_error"):
            click.echo(f"  ! message failed: {r['message_error']}")
    if dry_run and sendable:
        click.echo(f"dry run: {sendable} stage(s) would be sent — "
                   f"nothing sent, nothing recorded")
    if csv_path:
        click.echo(f"wrote check-due CSV: {csv_path} "
                   f"({len(results)} rows)")


# -- dashboard -------------------------------------------------------------
@cli.command()
@click.option("--port", type=int, default=8000, show_default=True,
              help="Port to listen on")
@click.option("--host", default="127.0.0.1", show_default=True,
              help="Host to bind (keep 127.0.0.1: localhost only)")
def dashboard(port, host):
    """Launch the InvoiceGuard web dashboard (local web UI)."""
    import uvicorn

    from .web.main import app, dashboard_token

    click.echo(f"InvoiceGuard dashboard: http://{host}:{port}/")
    if dashboard_token():
        click.echo("Dashboard token auth is ON — open the dashboard "
                   "with ?token=<your token> (or send an "
                   "'Authorization: Bearer <token>' header).")
    else:
        click.echo(
            "WARNING: no dashboard token configured — the dashboard "
            "pages are UNAUTHENTICATED. Set INVOICEGUARD_DASHBOARD_TOKEN "
            "or dashboard_token in the config file to require a token, "
            "especially before binding anything but 127.0.0.1.",
            err=True,
        )
    uvicorn.run(app, host=host, port=port)


def main():
    cli()
