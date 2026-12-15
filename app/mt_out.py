"""
app/mt_out.py
=============================================================================
WHAT THIS FILE IS
    Accounts payable: MONEY OUT. Pays approved vendor bills by ACH or wire
    through Modern Treasury, with the controls a finance team (and a bank's
    risk team) expects before money leaves the building.

THE FLOW
    Vendor bank details --> Modern Treasury counterparty + external account
    Maker:   POST /bills/{id}/submit   (open -> submitted)
    Checker: POST /bills/{id}/approve  (submitted -> approved -> payment order)
    Modern Treasury webhook --> fetch CURRENT status from the API --> act:
        completed -> book BillPayment in QuickBooks, bill = paid
        returned  -> void booking if any, reopen bill, exception with R-code
        failed / cancelled / denied / reversed -> reopen bill, exception

CONTROLS (each one is an interview talking point)
    1. Maker-checker: the approver must be a different person than the
       submitter (checked here AND by a CHECK constraint in the database).
    2. Vendor bank-change hold: if a vendor's bank account changed in the last
       VENDOR_HOLD_DAYS, payment is blocked and an exception is raised. This is
       the classic business-email-compromise fraud pattern.
    3. No double payments, three layers deep:
         a. compare-and-set status change (submitted -> approved happens once)
         b. a payment row is RESERVED before calling Modern Treasury; the
            one_live_payment_per_bill unique index rejects a second one
         c. an idempotency key per attempt, so a retried API call returns the
            original payment order instead of sending money twice
    4. Webhooks: HMAC-SHA256 signature check, duplicate skip, and the payment
       order is re-fetched from the API because events can arrive out of order.
    5. Book only on completion: a "sent" ACH can still be returned.

HOW TO TEST IT YOURSELF (Modern Treasury sandbox + ngrok)
    1. uvicorn app.main:app --reload    and    ngrok http 8000
       Add <ngrok-url>/webhooks/mt as a webhook endpoint in the MT dashboard.
    2. python scripts/setup_vendors.py  (gives each vendor a sandbox account)
    3. curl -X POST localhost:8000/bills/BILL-1/submit  -H "X-User: alice"
       curl -X POST localhost:8000/bills/BILL-1/approve -H "X-User: alice"  -> 409 (self-approval)
       curl -X POST localhost:8000/bills/BILL-1/approve -H "X-User: bob"    -> payment order created
    4. Watch GET /payments/BILL-1 move to "completed". A vendor set up with
       account 10003 ends "returned" with R03 and the bill reopens.
    5. curl -X PUT localhost:8000/vendors/VEN-1/bank-account -H "Content-Type: application/json" \
            -d '{"routing_number":"021000021","account_number":"123456789"}'
       then submit + approve one of that vendor's bills -> 409 "vendor on hold".
=============================================================================
"""

from __future__ import annotations

import hashlib
import hmac
import logging

from modern_treasury import ModernTreasury

from app import config, db, qbo

log = logging.getLogger("arap.mt")

# Modern Treasury statuses where this payment attempt is over and no money moved.
FAILURE_STATUSES = {"failed", "cancelled", "denied", "reversed", "stopped"}

_client: ModernTreasury | None = None


class ApprovalError(Exception):
    """A business rule blocked the action. Carries the HTTP status for the API layer."""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


class MTConfigError(Exception):
    """Modern Treasury keys are missing from .env."""


# =============================================================================
# CLIENT
# =============================================================================
def get_client() -> ModernTreasury:
    """Lazily create one Modern Treasury client (tests replace this function)."""
    global _client
    if not (config.MT_API_KEY and config.MT_ORG_ID):
        raise MTConfigError("MT_API_KEY / MT_ORG_ID are not set in .env")
    if _client is None:
        _client = ModernTreasury(api_key=config.MT_API_KEY,
                                 organization_id=config.MT_ORG_ID,
                                 webhook_key=config.MT_WEBHOOK_KEY or None)
    return _client


# =============================================================================
# VENDOR BANK ACCOUNTS (counterparties)
# =============================================================================
def set_vendor_bank_account(vendor_id: str, routing_number: str, account_number: str,
                            account_type: str = "checking") -> dict:
    """
    First time: create a Modern Treasury counterparty with this bank account.
    Later: add a NEW external account and start the fraud hold clock, because a
    bank-detail change is the most common sign of vendor-payment fraud.
    Only the last 4 digits are stored locally; the full number goes to MT only.
    """
    vendor = db.get_vendor(vendor_id)
    if not vendor:
        raise ApprovalError(f"Vendor {vendor_id} not found", 404)

    client = get_client()
    details = {
        "account_type": account_type,
        "routing_details": [{"routing_number": routing_number, "routing_number_type": "aba"}],
        "account_details": [{"account_number": account_number}],
    }
    # Idempotency key derived from a hash, so the account number itself is never put in a key.
    fingerprint = hashlib.sha256(f"{routing_number}:{account_number}".encode()).hexdigest()[:16]
    last4 = account_number[-4:]

    if not vendor["mt_counterparty_id"]:
        cp = client.counterparties.create(
            name=vendor["name"],
            email=vendor.get("email"),
            accounts=[details],
            metadata={"qbo_vendor_id": vendor["qbo_id"], "local_vendor_id": vendor_id},
            idempotency_key=f"cp-{vendor_id}-{fingerprint}",
        )
        db.update_vendor(vendor_id, mt_counterparty_id=cp.id,
                         mt_account_id=cp.accounts[0].id, account_last4=last4)
        changed = False
    else:
        account = client.external_accounts.create(
            counterparty_id=vendor["mt_counterparty_id"],
            party_name=vendor["name"],
            idempotency_key=f"ea-{vendor_id}-{fingerprint}",
            **details,
        )
        db.update_vendor(vendor_id, mt_account_id=account.id, account_last4=last4,
                         bank_changed_at=db.now())
        changed = True

    log.info("Vendor %s bank account set (****%s, changed=%s)", vendor_id, last4, changed)
    return {"vendor_id": vendor_id, "account_last4": last4, "bank_changed": changed,
            "hold_days": config.VENDOR_HOLD_DAYS if changed else 0}


# =============================================================================
# MAKER-CHECKER APPROVAL
# =============================================================================
def submit_bill(bill_id: str, user: str) -> dict:
    """Maker: request payment of an open bill."""
    bill = db.get_bill(bill_id)
    if not bill:
        raise ApprovalError(f"Bill {bill_id} not found", 404)
    if not db.transition_bill(bill_id, "open", "submitted",
                              submitted_by=user, submitted_at=db.now()):
        raise ApprovalError(f"Bill is {bill['status']}, only open bills can be submitted")
    return db.get_bill(bill_id)


def choose_rail(amount_cents: int) -> str:
    """ACH by default (cheap, 1-2 days, returnable); wire above the threshold (same-day, final)."""
    return "wire" if amount_cents > config.WIRE_THRESHOLD_CENTS else "ach"


def approve_bill(bill_id: str, user: str) -> dict:
    """
    Checker: approve a submitted bill and release ONE payment order.
    Every rule is checked before any money moves; the order of checks matters
    (cheap local checks first, the external API call last).
    """
    bill = db.get_bill(bill_id)

    # ---- Rule checks --------------------------------------------------------
    if not bill:
        raise ApprovalError(f"Bill {bill_id} not found", 404)
    if bill["status"] != "submitted":
        raise ApprovalError(f"Bill is {bill['status']}, only submitted bills can be approved")
    if bill["submitted_by"] == user:
        raise ApprovalError("Checker must differ from maker")
    if not bill["mt_account_id"]:
        raise ApprovalError("Vendor has no bank account on file; run scripts/setup_vendors.py")
    if db.vendor_on_hold(bill):
        db.add_exception("out", bill_id, "VENDOR_HOLD", amount_cents=bill["amount_cents"],
                         reason=f"{bill['vendor_name']} changed bank details on "
                                f"{bill['bank_changed_at']} UTC (new account ****{bill['account_last4']}).")
        raise ApprovalError(f"Vendor on hold: bank details changed within "
                            f"{config.VENDOR_HOLD_DAYS} days")
    if not config.MT_INTERNAL_ACCOUNT_ID:
        raise MTConfigError("MT_INTERNAL_ACCOUNT_ID is not set in .env")

    # ---- Layer 1: compare-and-set, only one approval can win -----------------
    approved_at = db.now()
    if not db.transition_bill(bill_id, "submitted", "approved",
                              approved_by=user, approved_at=approved_at):
        raise ApprovalError("Bill was approved by someone else a moment ago")

    # ---- Layer 2: reserve the payment slot in the DB before money moves ------
    rail = choose_rail(bill["amount_cents"])
    attempt = db.next_attempt(bill_id)
    idempotency_key = f"bill-{bill_id}-attempt-{attempt}"
    try:
        payment_id = db.insert_payment(bill_id, attempt, idempotency_key, rail,
                                       bill["amount_cents"], "creating",
                                       submitted_by=bill["submitted_by"], approved_by=user)
    except db.DuplicatePaymentError as exc:
        db.transition_bill(bill_id, "approved", "submitted", approved_by=None, approved_at=None)
        raise ApprovalError(str(exc)) from exc

    # ---- Layer 3: create the payment order with an idempotency key ----------
    try:
        po = get_client().payment_orders.create(
            type=rail,
            direction="credit",
            amount=bill["amount_cents"],                 # integer cents, straight through
            currency="USD",
            originating_account_id=config.MT_INTERNAL_ACCOUNT_ID,
            receiving_account_id=bill["mt_account_id"],
            description=f"Bill {bill.get('doc_number') or bill['qbo_id']} - {bill['vendor_name']}",
            remittance_information=f"Invoice {bill.get('doc_number') or bill['qbo_id']}",
            metadata={"bill_id": bill_id, "qbo_bill_id": bill["qbo_id"], "attempt": str(attempt)},
            idempotency_key=idempotency_key,
        )
    except Exception as exc:
        # Nothing was sent: release the reservation and put the bill back.
        db.delete_payment(payment_id)
        db.transition_bill(bill_id, "approved", "submitted", approved_by=None, approved_at=None)
        log.error("Payment order creation failed for %s: %s", bill_id, exc)
        raise ApprovalError(f"Modern Treasury rejected the payment: {exc}", 502) from exc

    db.update_payment(payment_id, mt_payment_order_id=po.id, status=po.status)
    return {"bill_id": bill_id, "payment_id": payment_id, "mt_payment_order_id": po.id,
            "rail": rail, "amount_cents": bill["amount_cents"], "status": po.status,
            "submitted_by": bill["submitted_by"], "approved_by": user}


# =============================================================================
# WEBHOOKS
# =============================================================================
def verify_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """
    Modern Treasury signs the RAW body with HMAC-SHA256 using your webhook key
    and sends the hex digest in X-Signature. compare_digest is constant-time,
    so an attacker can't guess the signature byte by byte from response timing.
    """
    if not config.MT_WEBHOOK_KEY or not signature_header:
        return False
    expected = hmac.new(config.MT_WEBHOOK_KEY.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def event_id_for(raw_body: bytes, headers: dict, body: dict) -> str:
    """
    Stable ID for duplicate detection: a provider-supplied ID if present,
    otherwise a hash of the raw body (a retried delivery has the identical body).
    """
    return (headers.get("x-event-id") or headers.get("x-webhook-id") or body.get("id")
            or hashlib.sha256(raw_body).hexdigest())


def handle_event(body: dict, topic: str | None) -> str:
    """Only payment_order events matter here; fetch current truth, then act on it."""
    data = body.get("data") or {}
    if (topic or data.get("object")) != "payment_order":
        return f"ignored topic {topic}"
    po_id = data.get("id")
    if not po_id:
        return "ignored: no payment order id"

    # Webhooks are the TRIGGER; the API is the SOURCE OF TRUTH. A late
    # "processing" event that arrives after "completed" fetches "completed".
    po = get_client().payment_orders.retrieve(po_id)
    return apply_status(po)


def _return_details(po_id: str) -> tuple[str, str]:
    """Look up the ACH return code (R02, R03...) for a returned payment order."""
    try:
        page = get_client().returns.list(returnable_id=po_id, returnable_type="payment_order")
        for ret in page:
            return (ret.code or "RETURN_OTHER"), (ret.reason or "")
    except Exception as exc:  # noqa: BLE001 - a lookup failure must not block reopening the bill
        log.warning("Could not fetch return code for %s: %s", po_id, exc)
    return "RETURN_OTHER", ""


def apply_status(po) -> str:
    """Move our payment and bill to match the payment order's current status (idempotent)."""
    payment = db.get_payment_by_po(po.id)
    if not payment:
        return f"ignored: unknown payment order {po.id}"
    status = po.status
    bill = db.get_bill(payment["bill_id"])

    # Already in this state: a duplicate or out-of-order event. Nothing to do.
    if payment["status"] == status:
        return f"no change ({status})"

    # ---- Completed: settle and book ------------------------------------------
    if status == "completed":
        db.update_payment(payment["id"], status="completed", completed_at=db.now())
        db.transition_bill(bill["id"], "approved", "paid")
        try:
            qbo_id = qbo.record_bill_payment(payment, bill["qbo_id"], bill["vendor_qbo_id"])
            db.update_payment(payment["id"], qbo_bill_payment_id=qbo_id)
            return "completed and booked"
        except qbo.QBOError as exc:
            db.add_exception("out", bill["id"], "QBO_BOOKING_FAILED",
                             reason=f"Vendor was paid but QuickBooks booking failed: {exc}",
                             amount_cents=payment["amount_cents"])
            return "completed, booking failed"

    # ---- Returned or failed: undo, reopen, raise exception -------------------
    if status == "returned" or status in FAILURE_STATUSES:
        if status == "returned":
            code, return_reason = _return_details(po.id)
        else:
            code, return_reason = "PAYMENT_FAILED", f"Payment order {status}."
        db.update_payment(payment["id"], status=status, return_code=code,
                          return_reason=return_reason)

        # ACH returns can arrive days AFTER completion; reverse the booking if made.
        if payment["qbo_bill_payment_id"]:
            try:
                qbo.reverse_bill_payment(payment["qbo_bill_payment_id"])
            except qbo.QBOError as exc:
                db.add_exception("out", bill["id"], "QBO_BOOKING_FAILED",
                                 reason=f"Payment returned but the QuickBooks booking could not "
                                        f"be voided: {exc}",
                                 next_step="Void the bill payment in QuickBooks manually.",
                                 amount_cents=payment["amount_cents"])

        db.reopen_bill(bill["id"])
        meaning, _ = db.playbook(code)
        db.add_exception("out", bill["id"], code,
                         reason=f"{bill['vendor_name']}: {meaning} {return_reason}".strip(),
                         amount_cents=payment["amount_cents"])
        return f"{status} ({code}), bill reopened"

    # ---- In progress (pending, processing, sent...): just track it -----------
    db.update_payment(payment["id"], status=status)
    return f"status {status}"
