"""
app/db.py
=============================================================================
WHAT THIS FILE IS
    The single place in the project that touches the database. Every other
    module calls these helpers instead of writing SQL itself, which keeps the
    business rules (one live payment per bill, exactly-once webhooks, compare-
    and-set status changes) in one auditable file.

WHAT IT PROVIDES
    * connect() / init_db() ..... SQLite connection + creates tables from
                                  sql/schema.sql
    * report(name, **params) .... runs a named query from sql/reports.sql
    * claim_webhook() ........... the duplicate-webhook check (exactly once)
    * add_exception() ........... raises a failure with a plain-English next
                                  step, using FAILURE_PLAYBOOK
    * save/get helpers .......... invoices, vendors, bills and payments

WHY SQLITE
    Zero setup, ships with Python, and real SQL (joins, partial unique indexes,
    CHECK constraints). The helpers are plain SQL, so moving to Postgres later
    is a connection-string change plus minor syntax tweaks.

HOW TO TEST IT YOURSELF
    python -c "from app import db; db.init_db(); print(db.report('cash_summary'))"
    -> creates data/arap.db and prints a zeroed cash summary.
    pytest -q tests/test_core.py   # exercises every rule in this file
=============================================================================
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app import config

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"

# Payment statuses that mean "this attempt is finished and did NOT move money".
# Mirrors the partial unique index in schema.sql.
FAILED_PAYMENT_STATUSES = ("returned", "failed", "cancelled", "denied", "reversed", "stopped")


class DuplicatePaymentError(Exception):
    """Raised when the database refuses a second live payment for the same bill."""


# =============================================================================
# FAILURE PLAYBOOK
# Return / failure codes mapped to a plain-English meaning and the next step a
# finance user should take. Every exception row is created from this table, so
# the AI assistant and the /exceptions report always speak the same language.
# =============================================================================
FAILURE_PLAYBOOK: dict[str, tuple[str, str]] = {
    # ---- Money out: ACH return codes (NACHA) --------------------------------
    "R01": ("Insufficient funds in the receiving account.",
            "Confirm with the vendor, then resubmit the bill for payment."),
    "R02": ("Account closed.",
            "Contact the vendor for new bank details; verify them by phone before updating."),
    "R03": ("No account / unable to locate account.",
            "Confirm the account and routing numbers with the vendor by phone, then update and resubmit."),
    "R04": ("Invalid account number.",
            "Get corrected account details from the vendor, verify them, then resubmit."),
    "R16": ("Account frozen.",
            "Ask the vendor for an alternate account; do not retry the frozen one."),
    "R29": ("Corporate customer advises not authorized.",
            "Vendor's bank blocked the debit/credit; ask vendor to whitelist our company ID."),
    "RETURN_OTHER": ("The payment was returned by the receiving bank.",
                     "Review the return reason in Modern Treasury and contact the vendor."),
    "PAYMENT_FAILED": ("Modern Treasury could not send the payment.",
                       "Check the payment order in Modern Treasury, fix the cause, and resubmit the bill."),
    "VENDOR_HOLD": ("Vendor bank details changed recently (possible business email compromise).",
                    "Call the vendor on a number already on file (not from the change request) to confirm the new account before releasing."),
    "QBO_BOOKING_FAILED": ("Payment succeeded but could not be booked in QuickBooks.",
                           "Reconnect QuickBooks at /qbo/connect, then call POST /qbo/rebook."),
    # ---- Money in: Stripe ---------------------------------------------------
    "card_failed": ("Customer's payment attempt failed.",
                    "Ask the customer to update their payment method on the hosted invoice page."),
    "dispute": ("Customer disputed the charge with their bank.",
                "Gather evidence (invoice, contract, delivery proof) and respond in Stripe before the deadline."),
    "refund": ("A payment was refunded to the customer.",
               "Confirm the refund was intended and reverse or adjust the QuickBooks payment."),
}


def playbook(code: str) -> tuple[str, str]:
    """Look up meaning + next step for a code; unknown ACH returns fall back safely."""
    if code in FAILURE_PLAYBOOK:
        return FAILURE_PLAYBOOK[code]
    if code.startswith("R"):
        return FAILURE_PLAYBOOK["RETURN_OTHER"]
    return ("Unexpected failure.", "Investigate in the provider dashboard.")


# =============================================================================
# CONNECTION AND SETUP
# =============================================================================
def now() -> str:
    """UTC timestamp in the same format SQLite's datetime('now') produces."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """
    Open a connection, commit if the block succeeds, roll back if it raises.
    Each call opens a fresh connection, which is safe for FastAPI's threadpool.
    """
    path = Path(config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create all tables and indexes from sql/schema.sql (safe to run repeatedly)."""
    schema = (SQL_DIR / "schema.sql").read_text()
    with connect() as conn:
        conn.executescript(schema)


def _rows(cursor: sqlite3.Cursor) -> list[dict]:
    return [dict(r) for r in cursor.fetchall()]


def _one(cursor: sqlite3.Cursor) -> dict | None:
    row = cursor.fetchone()
    return dict(row) if row else None


def _update(table: str, key_col: str, key: Any, fields: dict, allowed: set[str]) -> None:
    """
    Generic UPDATE helper. Column names are checked against an allow-list, and
    values are always bound as parameters, so callers can't inject SQL.
    """
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"Cannot update {table} columns: {sorted(bad)}")
    if not fields:
        return
    assignments = ", ".join(f"{col} = :{col}" for col in fields)
    with connect() as conn:
        conn.execute(
            f"UPDATE {table} SET {assignments}, updated_at = :_now WHERE {key_col} = :_key",
            {**fields, "_now": now(), "_key": key},
        )


# =============================================================================
# REPORTS (named queries in sql/reports.sql)
# =============================================================================
def _load_reports() -> dict[str, str]:
    """Split reports.sql on '-- name: x' markers into {name: sql}."""
    text = (SQL_DIR / "reports.sql").read_text()
    queries: dict[str, str] = {}
    current = None
    for line in text.splitlines():
        if line.strip().startswith("-- name:"):
            current = line.split(":", 1)[1].strip()
            queries[current] = ""
        elif current:
            queries[current] += line + "\n"
    return queries


def report(name: str, **params: Any) -> list[dict]:
    """Run a named report. Missing date bounds default to 'all time'."""
    queries = _load_reports()
    if name not in queries:
        raise KeyError(f"Unknown report: {name}. Available: {sorted(queries)}")
    defaults = {"start": "0000-01-01", "end": "9999-12-31", "stuck_days": config.STUCK_AFTER_DAYS}
    bound = {**defaults, **{k: v for k, v in params.items() if v is not None}}
    with connect() as conn:
        return _rows(conn.execute(queries[name], bound))


# =============================================================================
# WEBHOOKS: exactly-once processing
# claim_webhook() inserts the event ID first. If the insert succeeds, this
# request owns the event and processes it. If it fails (primary key clash),
# the event was already handled and is skipped. If processing then crashes,
# release_webhook() deletes the claim so the provider's retry is processed.
# =============================================================================
def claim_webhook(source: str, event_id: str, event_type: str | None = None) -> bool:
    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO webhook_log (source, event_id, event_type) VALUES (?, ?, ?)",
                (source, event_id, event_type),
            )
        return True
    except sqlite3.IntegrityError:
        return False


def release_webhook(source: str, event_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM webhook_log WHERE source = ? AND event_id = ?", (source, event_id))


# =============================================================================
# EXCEPTIONS
# =============================================================================
def add_exception(side: str, ref_id: str, code: str, reason: str | None = None,
                  next_step: str | None = None, amount_cents: int | None = None) -> int | None:
    """
    Raise a failure. Reason/next step default to the playbook entry for `code`.
    Returns the new id, or None if the same problem is already open (deduped by
    the one_open_exception_per_problem index).
    """
    default_reason, default_step = playbook(code)
    with connect() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO exceptions
                   (side, ref_id, code, reason, next_step, amount_cents)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (side, ref_id, code, reason or default_reason, next_step or default_step, amount_cents),
        )
        return cur.lastrowid if cur.rowcount else None


def resolve_exception(exception_id: int, user: str) -> bool:
    with connect() as conn:
        cur = conn.execute(
            """UPDATE exceptions SET status = 'resolved', resolved_by = ?, resolved_at = ?
               WHERE id = ? AND status = 'open'""",
            (user, now(), exception_id),
        )
        return cur.rowcount == 1


def list_exceptions(ref_id: str | None = None) -> list[dict]:
    with connect() as conn:
        if ref_id:
            return _rows(conn.execute(
                "SELECT * FROM exceptions WHERE ref_id = ? ORDER BY id DESC", (ref_id,)))
        return _rows(conn.execute("SELECT * FROM exceptions ORDER BY id DESC"))


# =============================================================================
# INVOICES (money in)
# =============================================================================
INVOICE_COLUMNS = {
    "status", "stripe_customer_id", "stripe_invoice_id", "stripe_payment_intent_id",
    "stripe_charge_id", "hosted_invoice_url", "fee_cents", "refunded_cents",
    "paid_at", "qbo_payment_id", "customer_email",
}


def upsert_invoice(qbo_id: str, qbo_customer_id: str, customer_name: str,
                   customer_email: str | None, doc_number: str | None, amount_cents: int) -> str:
    """Insert or refresh an invoice from QuickBooks. Never overwrites a paid invoice's amount."""
    invoice_id = f"INV-{qbo_id}"
    with connect() as conn:
        conn.execute(
            """INSERT INTO invoices (id, qbo_id, qbo_customer_id, customer_name,
                                     customer_email, doc_number, amount_cents)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(qbo_id) DO UPDATE SET
                   customer_name  = excluded.customer_name,
                   customer_email = COALESCE(excluded.customer_email, invoices.customer_email),
                   doc_number     = excluded.doc_number,
                   amount_cents   = CASE WHEN invoices.status = 'open'
                                         THEN excluded.amount_cents ELSE invoices.amount_cents END,
                   updated_at     = datetime('now')""",
            (invoice_id, qbo_id, qbo_customer_id, customer_name, customer_email, doc_number, amount_cents),
        )
    return invoice_id


def get_invoice(invoice_id: str) -> dict | None:
    with connect() as conn:
        return _one(conn.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)))


def get_invoice_by_qbo_id(qbo_id: str) -> dict | None:
    with connect() as conn:
        return _one(conn.execute("SELECT * FROM invoices WHERE qbo_id = ?", (qbo_id,)))


def find_invoice_by_stripe_payment(charge_id: str | None = None,
                                   payment_intent_id: str | None = None) -> dict | None:
    """Map a Stripe charge / PaymentIntent (from a refund or dispute) back to our invoice."""
    with connect() as conn:
        return _one(conn.execute(
            """SELECT * FROM invoices
               WHERE (stripe_charge_id = :c AND :c IS NOT NULL)
                  OR (stripe_payment_intent_id = :p AND :p IS NOT NULL)""",
            {"c": charge_id, "p": payment_intent_id},
        ))


def list_invoices(status: str | None = None) -> list[dict]:
    with connect() as conn:
        if status:
            return _rows(conn.execute("SELECT * FROM invoices WHERE status = ? ORDER BY id", (status,)))
        return _rows(conn.execute("SELECT * FROM invoices ORDER BY id"))


def update_invoice(invoice_id: str, **fields: Any) -> None:
    _update("invoices", "id", invoice_id, fields, INVOICE_COLUMNS)


def mark_invoice_paid(invoice_id: str, **fields: Any) -> bool:
    """
    Compare-and-set: only a not-yet-paid invoice becomes paid. Returns False if it
    was already paid, so a replayed or out-of-order event can't double-book it.
    """
    bad = set(fields) - INVOICE_COLUMNS
    if bad:
        raise ValueError(f"Cannot update invoices columns: {sorted(bad)}")
    sets = "".join(f", {col} = :{col}" for col in fields)
    with connect() as conn:
        cur = conn.execute(
            f"""UPDATE invoices SET status = 'paid', paid_at = :_now, updated_at = :_now{sets}
                WHERE id = :_id AND status IN ('open', 'sent')""",
            {**fields, "_now": now(), "_id": invoice_id},
        )
        return cur.rowcount == 1


# =============================================================================
# VENDORS
# =============================================================================
VENDOR_COLUMNS = {"mt_counterparty_id", "mt_account_id", "account_last4", "bank_changed_at", "email"}


def upsert_vendor(qbo_id: str, name: str, email: str | None = None) -> str:
    vendor_id = f"VEN-{qbo_id}"
    with connect() as conn:
        conn.execute(
            """INSERT INTO vendors (id, qbo_id, name, email) VALUES (?, ?, ?, ?)
               ON CONFLICT(qbo_id) DO UPDATE SET
                   name = excluded.name,
                   email = COALESCE(excluded.email, vendors.email),
                   updated_at = datetime('now')""",
            (vendor_id, qbo_id, name, email),
        )
    return vendor_id


def get_vendor(vendor_id: str) -> dict | None:
    with connect() as conn:
        return _one(conn.execute("SELECT * FROM vendors WHERE id = ?", (vendor_id,)))


def list_vendors() -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute("SELECT * FROM vendors ORDER BY name"))


def update_vendor(vendor_id: str, **fields: Any) -> None:
    _update("vendors", "id", vendor_id, fields, VENDOR_COLUMNS)


def vendor_on_hold(vendor: dict) -> bool:
    """True if the vendor's bank details changed within VENDOR_HOLD_DAYS (fraud control)."""
    changed = vendor.get("bank_changed_at")
    if not changed:
        return False
    changed_at = datetime.strptime(changed, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - changed_at < timedelta(days=config.VENDOR_HOLD_DAYS)


# =============================================================================
# BILLS (money out)
# =============================================================================
BILL_COLUMNS = {"submitted_by", "submitted_at", "approved_by", "approved_at"}


def upsert_bill(qbo_id: str, vendor_id: str, doc_number: str | None,
                amount_cents: int, due_date: str | None) -> str:
    """Insert or refresh a bill from QuickBooks. Amount only changes while still open."""
    bill_id = f"BILL-{qbo_id}"
    with connect() as conn:
        conn.execute(
            """INSERT INTO bills (id, qbo_id, vendor_id, doc_number, amount_cents, due_date)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(qbo_id) DO UPDATE SET
                   doc_number   = excluded.doc_number,
                   due_date     = excluded.due_date,
                   amount_cents = CASE WHEN bills.status = 'open'
                                       THEN excluded.amount_cents ELSE bills.amount_cents END,
                   updated_at   = datetime('now')""",
            (bill_id, qbo_id, vendor_id, doc_number, amount_cents, due_date),
        )
    return bill_id


def get_bill(bill_id: str) -> dict | None:
    """Bill joined with its vendor's name and bank status (never the full account number)."""
    with connect() as conn:
        return _one(conn.execute(
            """SELECT b.*, v.name AS vendor_name, v.qbo_id AS vendor_qbo_id,
                      v.mt_account_id, v.account_last4, v.bank_changed_at
               FROM bills b JOIN vendors v ON v.id = b.vendor_id
               WHERE b.id = ?""",
            (bill_id,),
        ))


def list_bills(status: str | None = None) -> list[dict]:
    sql = """SELECT b.*, v.name AS vendor_name, v.account_last4
             FROM bills b JOIN vendors v ON v.id = b.vendor_id"""
    with connect() as conn:
        if status:
            return _rows(conn.execute(sql + " WHERE b.status = ? ORDER BY b.id", (status,)))
        return _rows(conn.execute(sql + " ORDER BY b.id"))


def transition_bill(bill_id: str, from_status: str, to_status: str, **fields: Any) -> bool:
    """
    Compare-and-set status change: succeeds ONLY if the bill is still in
    `from_status`. Two checkers clicking approve at the same moment can't both
    win, because the second UPDATE matches zero rows.
    """
    bad = set(fields) - BILL_COLUMNS
    if bad:
        raise ValueError(f"Cannot update bills columns: {sorted(bad)}")
    sets = "".join(f", {col} = :{col}" for col in fields)
    with connect() as conn:
        cur = conn.execute(
            f"""UPDATE bills SET status = :_to, updated_at = :_now{sets}
                WHERE id = :_id AND status = :_from""",
            {**fields, "_to": to_status, "_from": from_status, "_now": now(), "_id": bill_id},
        )
        return cur.rowcount == 1


def reopen_bill(bill_id: str) -> None:
    """After a return/failure: back to 'open' and clear approvals so maker-checker runs again."""
    with connect() as conn:
        conn.execute(
            """UPDATE bills SET status = 'open', submitted_by = NULL, submitted_at = NULL,
                   approved_by = NULL, approved_at = NULL, updated_at = ?
               WHERE id = ?""",
            (now(), bill_id),
        )


# =============================================================================
# PAYMENTS (one row per attempt)
# =============================================================================
PAYMENT_COLUMNS = {"mt_payment_order_id", "status", "return_code", "return_reason",
                   "qbo_bill_payment_id", "completed_at"}


def next_attempt(bill_id: str) -> int:
    with connect() as conn:
        row = conn.execute("SELECT COALESCE(MAX(attempt), 0) + 1 FROM payments WHERE bill_id = ?",
                           (bill_id,)).fetchone()
        return int(row[0])


def insert_payment(bill_id: str, attempt: int, idempotency_key: str, rail: str,
                   amount_cents: int, status: str, submitted_by: str, approved_by: str,
                   mt_payment_order_id: str | None = None) -> int:
    """Record a payment attempt. The partial unique index blocks a second live one."""
    try:
        with connect() as conn:
            cur = conn.execute(
                """INSERT INTO payments (bill_id, attempt, idempotency_key, rail, amount_cents,
                                         status, submitted_by, approved_by, mt_payment_order_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (bill_id, attempt, idempotency_key, rail, amount_cents, status,
                 submitted_by, approved_by, mt_payment_order_id),
            )
            return int(cur.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise DuplicatePaymentError(f"Bill {bill_id} already has a live payment") from exc


def delete_payment(payment_id: int) -> None:
    """Release a reserved payment slot when the provider call failed before money moved."""
    with connect() as conn:
        conn.execute("DELETE FROM payments WHERE id = ? AND mt_payment_order_id IS NULL", (payment_id,))


def get_payment_by_po(mt_payment_order_id: str) -> dict | None:
    with connect() as conn:
        return _one(conn.execute("SELECT * FROM payments WHERE mt_payment_order_id = ?",
                                 (mt_payment_order_id,)))


def list_payments(bill_id: str) -> list[dict]:
    with connect() as conn:
        return _rows(conn.execute("SELECT * FROM payments WHERE bill_id = ? ORDER BY attempt",
                                  (bill_id,)))


def update_payment(payment_id: int, **fields: Any) -> None:
    _update("payments", "id", payment_id, fields, PAYMENT_COLUMNS)


def unbooked_items() -> dict[str, list[dict]]:
    """Paid invoices and completed payments not yet in QuickBooks (for POST /qbo/rebook)."""
    with connect() as conn:
        invoices = _rows(conn.execute(
            "SELECT * FROM invoices WHERE status = 'paid' AND qbo_payment_id IS NULL"))
        payments = _rows(conn.execute(
            """SELECT p.*, b.qbo_id AS bill_qbo_id, v.qbo_id AS vendor_qbo_id
               FROM payments p JOIN bills b ON b.id = p.bill_id JOIN vendors v ON v.id = b.vendor_id
               WHERE p.status = 'completed' AND p.qbo_bill_payment_id IS NULL"""))
    return {"invoices": invoices, "payments": payments}
