"""
app/qbo.py
=============================================================================
WHAT THIS FILE IS
    The ERP side. QuickBooks Online is the system of record: open invoices,
    vendors and bills come FROM QuickBooks, and every settled payment is booked
    BACK into QuickBooks so the books match the bank without manual entry.

WHAT IT DOES
    1. OAuth 2.0 connect/callback (Accounting scope only, the narrowest scope),
       with a CSRF `state` check.
    2. Token storage and automatic refresh. Intuit rotates the refresh token,
       so the NEW refresh token is saved every time (forgetting this is the #1
       QuickBooks integration bug: everything works for a day, then breaks).
    3. Sync: pulls open invoices, vendors and open bills into SQLite.
    4. Booking: records a customer Payment against an invoice, records a
       BillPayment against a bill, and voids a BillPayment if an ACH is returned.
    5. Rebook: retries any payment that settled but failed to book (e.g. while
       QuickBooks was disconnected).

MONEY HANDLING
    QuickBooks returns amounts as decimals ("1250.50"). They're converted with
    Decimal (never float) to integer cents on the way in, and back to Decimal
    on the way out.

HOW TO TEST IT YOURSELF (needs an Intuit Developer sandbox, see README)
    1. uvicorn app.main:app --reload
    2. Open http://localhost:8000/qbo/connect and approve the sandbox company.
       -> data/.qbo_tokens.json is created (git-ignored, chmod 600).
    3. curl -X POST localhost:8000/sync/quickbooks
       -> {"invoices": N, "vendors": N, "bills": N}
    4. curl localhost:8000/invoices and curl localhost:8000/bills
    5. Wait > 1 hour and sync again: it should still work (token auto-refresh).
=============================================================================
"""

from __future__ import annotations

import json
import os
import secrets
import time
from decimal import ROUND_HALF_UP, Decimal

from intuitlib.client import AuthClient
from intuitlib.enums import Scopes
from quickbooks import QuickBooks
from quickbooks.objects.base import LinkedTxn, Ref
from quickbooks.objects.bill import Bill
from quickbooks.objects.billpayment import BillPayment, BillPaymentLine, CheckPayment
from quickbooks.objects.invoice import Invoice
from quickbooks.objects.payment import Payment, PaymentLine
from quickbooks.objects.vendor import Vendor

from app import config, db

# In-memory store of OAuth `state` values we issued (CSRF protection for the
# callback). Fine for a single local process; production would use a session.
_pending_states: set[str] = set()

# Refresh the access token this many seconds before it actually expires.
_REFRESH_MARGIN_SECONDS = 300


class QBOError(Exception):
    """Any QuickBooks failure. Callers turn this into an exception row, not a crash."""


class QBONotConnected(QBOError):
    """No tokens saved yet: the user must visit /qbo/connect first."""


# =============================================================================
# MONEY CONVERSION (Decimal only, never float)
# =============================================================================
def to_cents(amount) -> int:
    """'1250.505' -> 125051 (bankers would argue; we use standard half-up)."""
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def from_cents(cents: int) -> Decimal:
    """125050 -> Decimal('1250.50') for QuickBooks."""
    return (Decimal(cents) / 100).quantize(Decimal("0.01"))


# =============================================================================
# OAUTH 2.0: connect, callback, token storage and refresh
# =============================================================================
def _auth_client(**tokens) -> AuthClient:
    return AuthClient(
        client_id=config.QBO_CLIENT_ID,
        client_secret=config.QBO_CLIENT_SECRET,
        redirect_uri=config.QBO_REDIRECT_URI,
        environment=config.QBO_ENVIRONMENT,
        **tokens,
    )


def _load_tokens() -> dict | None:
    path = config.QBO_TOKEN_FILE
    if not path.exists():
        return None
    return json.loads(path.read_text())


def _save_tokens(tokens: dict) -> None:
    """Write tokens to a git-ignored file readable only by the current user."""
    path = config.QBO_TOKEN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(tokens, indent=2))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # Windows ignores POSIX permissions; the file is still git-ignored


def connect_url() -> str:
    """Step 1 of OAuth: build Intuit's consent URL (GET /qbo/connect redirects here)."""
    if not (config.QBO_CLIENT_ID and config.QBO_CLIENT_SECRET):
        raise QBOError("QBO_CLIENT_ID / QBO_CLIENT_SECRET are not set in .env")
    state = secrets.token_urlsafe(24)
    _pending_states.add(state)
    return _auth_client(state_token=state).get_authorization_url([Scopes.ACCOUNTING])


def handle_callback(code: str, realm_id: str, state: str) -> dict:
    """Step 2 of OAuth: verify `state`, swap the one-time code for tokens, save them."""
    if state not in _pending_states:
        raise QBOError("OAuth state mismatch: start again at /qbo/connect")
    _pending_states.discard(state)

    auth = _auth_client()
    auth.get_bearer_token(code, realm_id=realm_id)
    tokens = {
        "realm_id": realm_id,
        "access_token": auth.access_token,
        "refresh_token": auth.refresh_token,
        "expires_at": time.time() + int(auth.expires_in or 3600),
    }
    _save_tokens(tokens)
    return {"connected": True, "realm_id": realm_id}


def is_connected() -> bool:
    return _load_tokens() is not None


def get_client() -> QuickBooks:
    """
    Return an authenticated QuickBooks client, refreshing the access token
    first if it's about to expire. The rotated refresh token is saved
    immediately. If refresh fails (e.g. refresh token revoked or older than
    100 days), raise QBONotConnected so callers stop booking and log it.
    """
    tokens = _load_tokens()
    if not tokens:
        raise QBONotConnected("QuickBooks is not connected. Visit /qbo/connect.")

    auth = _auth_client(access_token=tokens["access_token"],
                        refresh_token=tokens["refresh_token"],
                        realm_id=tokens["realm_id"])

    if time.time() > tokens.get("expires_at", 0) - _REFRESH_MARGIN_SECONDS:
        try:
            auth.refresh(refresh_token=tokens["refresh_token"])
        except Exception as exc:  # intuitlib raises AuthClientError
            raise QBONotConnected(f"QuickBooks token refresh failed; reconnect at /qbo/connect ({exc})") from exc
        tokens.update(
            access_token=auth.access_token,
            refresh_token=auth.refresh_token,          # Intuit rotates this: always save it
            expires_at=time.time() + int(auth.expires_in or 3600),
        )
        _save_tokens(tokens)

    return QuickBooks(
        auth_client=auth,
        refresh_token=tokens["refresh_token"],
        company_id=tokens["realm_id"] or config.QBO_REALM_ID,
        minorversion=config.QBO_MINOR_VERSION,
    )


# =============================================================================
# SYNC: QuickBooks -> SQLite
# =============================================================================
def _ref(value: str, name: str | None = None) -> Ref:
    ref = Ref()
    ref.value = value
    if name:
        ref.name = name
    return ref


def sync_all() -> dict:
    """Pull open invoices, all active vendors and open bills. Safe to run repeatedly."""
    qb = get_client()
    counts = {"invoices": 0, "vendors": 0, "bills": 0}

    try:
        # ---- Money in: open customer invoices --------------------------------
        for inv in Invoice.where("Balance > '0'", max_results=1000, qb=qb):
            email = inv.BillEmail.Address if getattr(inv, "BillEmail", None) else None
            db.upsert_invoice(
                qbo_id=str(inv.Id),
                qbo_customer_id=str(inv.CustomerRef.value),
                customer_name=inv.CustomerRef.name or f"Customer {inv.CustomerRef.value}",
                customer_email=email,
                doc_number=inv.DocNumber,
                amount_cents=to_cents(inv.Balance),
            )
            counts["invoices"] += 1

        # ---- Money out: vendors (bank details are added separately, see
        #      scripts/setup_vendors.py, because QuickBooks doesn't hold them) --
        for ven in Vendor.where("Active = true", max_results=1000, qb=qb):
            email = ven.PrimaryEmailAddr.Address if getattr(ven, "PrimaryEmailAddr", None) else None
            db.upsert_vendor(qbo_id=str(ven.Id), name=ven.DisplayName, email=email)
            counts["vendors"] += 1

        # ---- Money out: open bills -------------------------------------------
        for bill in Bill.where("Balance > '0'", max_results=1000, qb=qb):
            vendor_id = db.upsert_vendor(qbo_id=str(bill.VendorRef.value),
                                         name=bill.VendorRef.name or f"Vendor {bill.VendorRef.value}")
            db.upsert_bill(
                qbo_id=str(bill.Id),
                vendor_id=vendor_id,
                doc_number=bill.DocNumber,
                amount_cents=to_cents(bill.Balance),
                due_date=bill.DueDate,
            )
            counts["bills"] += 1
    except QBOError:
        raise
    except Exception as exc:
        raise QBOError(f"QuickBooks sync failed: {exc}") from exc

    return counts


# =============================================================================
# BOOKING: SQLite -> QuickBooks
# =============================================================================
def record_invoice_payment(invoice: dict) -> str:
    """
    Book a Stripe payment against its QuickBooks invoice (marks it paid in QBO).
    The Stripe invoice ID goes in PaymentRefNum and the Stripe fee in the memo,
    so an accountant can trace QBO -> Stripe without opening this app.
    """
    qb = get_client()
    try:
        amount = from_cents(invoice["amount_cents"])

        link = LinkedTxn()
        link.TxnId = invoice["qbo_id"]
        link.TxnType = "Invoice"

        line = PaymentLine()
        line.Amount = amount
        line.LinkedTxn.append(link)

        payment = Payment()
        payment.CustomerRef = _ref(invoice["qbo_customer_id"])
        payment.TotalAmt = amount
        payment.Line.append(line)
        payment.PaymentRefNum = (invoice.get("stripe_invoice_id") or "")[:21]  # QBO max length 21
        payment.PrivateNote = (
            f"Paid via Stripe invoice {invoice.get('stripe_invoice_id')}; "
            f"Stripe fee ${from_cents(invoice.get('fee_cents') or 0)}"
        )
        payment.save(qb=qb)
        return str(payment.Id)
    except Exception as exc:
        raise QBOError(f"Could not book payment for {invoice['id']}: {exc}") from exc


def record_bill_payment(payment: dict, bill_qbo_id: str, vendor_qbo_id: str) -> str:
    """
    Book a completed Modern Treasury payment as a QuickBooks BillPayment
    (marks the bill paid in QBO). Called ONLY when the payment has completed,
    never when it is merely sent, because an ACH can still be returned.
    """
    if not config.QBO_BANK_ACCOUNT_ID:
        raise QBOError("QBO_BANK_ACCOUNT_ID is not set in .env")
    qb = get_client()
    try:
        amount = from_cents(payment["amount_cents"])

        link = LinkedTxn()
        link.TxnId = bill_qbo_id
        link.TxnType = "Bill"

        line = BillPaymentLine()
        line.Amount = amount
        line.LinkedTxn.append(link)

        check = CheckPayment()
        check.BankAccountRef = _ref(config.QBO_BANK_ACCOUNT_ID)

        bp = BillPayment()
        bp.PayType = "Check"                # QBO's type for bank-account payments (ACH/wire included)
        bp.VendorRef = _ref(vendor_qbo_id)
        bp.TotalAmt = amount
        bp.CheckPayment = check
        bp.Line.append(line)
        bp.DocNumber = f"MT-{str(payment.get('mt_payment_order_id', ''))[:8]}"
        bp.PrivateNote = (f"Modern Treasury {payment['rail'].upper()} payment order "
                          f"{payment.get('mt_payment_order_id')}")
        bp.save(qb=qb)
        return str(bp.Id)
    except Exception as exc:
        raise QBOError(f"Could not book bill payment for {payment['bill_id']}: {exc}") from exc


def reverse_bill_payment(qbo_bill_payment_id: str) -> None:
    """
    An ACH can be returned AFTER it completed and was booked. Void (not delete)
    the BillPayment so the bill reopens in QBO and the audit trail is kept.
    """
    qb = get_client()
    try:
        bp = BillPayment.get(qbo_bill_payment_id, qb=qb)
        bp.void(qb=qb)
    except Exception as exc:
        raise QBOError(f"Could not void bill payment {qbo_bill_payment_id}: {exc}") from exc


def rebook_pending() -> dict:
    """Retry booking for anything that settled while QuickBooks was unavailable."""
    pending = db.unbooked_items()
    result = {"invoices_booked": 0, "payments_booked": 0, "errors": []}

    for inv in pending["invoices"]:
        try:
            db.update_invoice(inv["id"], qbo_payment_id=record_invoice_payment(inv))
            result["invoices_booked"] += 1
        except QBOError as exc:
            result["errors"].append(str(exc))

    for pay in pending["payments"]:
        try:
            qbo_id = record_bill_payment(pay, pay["bill_qbo_id"], pay["vendor_qbo_id"])
            db.update_payment(pay["id"], qbo_bill_payment_id=qbo_id)
            result["payments_booked"] += 1
        except QBOError as exc:
            result["errors"].append(str(exc))

    return result
