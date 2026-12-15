"""
app/stripe_in.py
=============================================================================
WHAT THIS FILE IS
    Accounts receivable: MONEY IN. Turns open QuickBooks invoices into Stripe
    invoices the customer can pay online, and reacts to Stripe's webhooks when
    they pay, fail to pay, get refunded or dispute the charge.

THE FLOW
    QuickBooks invoice --(send_invoice)--> Stripe invoice + hosted payment page
    Customer pays ------> Stripe webhook --> handle_event()
        invoice.paid            -> mark paid, fetch Stripe fee, book in QuickBooks
        invoice.payment_failed  -> exception: ask customer to update payment method
        charge.refunded         -> record refund, exception to adjust the books
        charge.dispute.created  -> exception with the evidence deadline

KEY DESIGN CHOICES
    * Traceability: the QuickBooks invoice ID is stored in Stripe metadata, and
      the Stripe invoice ID is stored locally and in QuickBooks, so any record
      can be traced to the other two systems.
    * Idempotency keys on every Stripe create call, so a retry after a timeout
      returns the original object instead of creating a duplicate. Stripe keeps
      keys for 24 hours, so the LOCAL record (stripe_invoice_id) is checked
      first and is the long-term guard against re-sending.
    * Webhook payloads are verified with Stripe's SDK before being trusted.
    * Out-of-order safety: "paid" is a compare-and-set in the database, so a
      replayed or late event can never double-book a payment.

HOW TO TEST IT YOURSELF (Stripe test mode + Stripe CLI)
    1. Terminal A: uvicorn app.main:app --reload
    2. Terminal B: stripe listen --forward-to localhost:8000/webhooks/stripe
       (copy the printed whsec_... into STRIPE_WEBHOOK_SECRET in .env, restart A)
    3. curl -X POST localhost:8000/invoices/send     -> returns hosted payment links
    4. Open a link and pay with:
         4242 4242 4242 4242  -> success: invoice becomes "paid", fee recorded
         4000 0000 0000 0341  -> card fails: appears in GET /exceptions
         4000 0000 0000 0259  -> payment succeeds then is disputed
    5. Replay an event: stripe events resend <evt_id>  -> nothing changes
=============================================================================
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import stripe

from app import config, db, qbo

log = logging.getLogger("arap.stripe")


class StripeConfigError(Exception):
    """Stripe keys are missing from .env."""


# =============================================================================
# SETUP
# =============================================================================
def _configure() -> None:
    if not config.STRIPE_SECRET_KEY:
        raise StripeConfigError("STRIPE_SECRET_KEY is not set in .env")
    stripe.api_key = config.STRIPE_SECRET_KEY


def _id(value) -> str | None:
    """Stripe fields can be an ID string or an expanded object; return the ID either way."""
    if value is None or isinstance(value, str):
        return value
    return getattr(value, "id", None)


# =============================================================================
# SENDING INVOICES (QuickBooks invoice -> Stripe invoice)
# =============================================================================
def _stripe_customer_for(invoice: dict) -> str:
    """Reuse the Stripe customer if any invoice for this QBO customer already has one."""
    for other in db.list_invoices():
        if other["qbo_customer_id"] == invoice["qbo_customer_id"] and other["stripe_customer_id"]:
            return other["stripe_customer_id"]
    customer = stripe.Customer.create(
        name=invoice["customer_name"],
        email=invoice["customer_email"],
        metadata={"qbo_customer_id": invoice["qbo_customer_id"]},
        idempotency_key=f"cust-{invoice['qbo_customer_id']}",
    )
    return customer.id


def send_invoice(invoice: dict) -> dict:
    """
    Create, finalize and email one Stripe invoice. Each step's result is saved
    locally right away, so if anything fails half-way, re-running resumes from
    where it stopped instead of starting over (and never double-invoices).
    """
    _configure()
    if not invoice.get("customer_email"):
        return {"invoice_id": invoice["id"], "skipped": "customer has no email in QuickBooks"}

    qbo_id = invoice["qbo_id"]

    # ---- Step 1: customer -------------------------------------------------------
    customer_id = invoice.get("stripe_customer_id") or _stripe_customer_for(invoice)
    db.update_invoice(invoice["id"], stripe_customer_id=customer_id)

    # ---- Step 2: draft invoice (or resume the one we already created) ----------
    if invoice.get("stripe_invoice_id"):
        si = stripe.Invoice.retrieve(invoice["stripe_invoice_id"])
    else:
        si = stripe.Invoice.create(
            customer=customer_id,
            collection_method="send_invoice",
            days_until_due=config.STRIPE_DAYS_UNTIL_DUE,
            description=f"QuickBooks invoice #{invoice.get('doc_number') or qbo_id}",
            metadata={"qbo_invoice_id": qbo_id, "local_invoice_id": invoice["id"]},
            idempotency_key=f"inv-{qbo_id}",
        )
        db.update_invoice(invoice["id"], stripe_invoice_id=si.id)

    # ---- Step 3: line item, finalize, send --------------------------------------
    if si.status == "draft":
        if not si.amount_due:
            stripe.InvoiceItem.create(
                customer=customer_id,
                invoice=si.id,
                amount=invoice["amount_cents"],          # integer cents, straight through
                currency="usd",
                description=f"Invoice #{invoice.get('doc_number') or qbo_id}",
                idempotency_key=f"item-{qbo_id}",
            )
        si = stripe.Invoice.finalize_invoice(si.id, idempotency_key=f"fin-{qbo_id}")
        si = stripe.Invoice.send_invoice(si.id, idempotency_key=f"send-{qbo_id}")

    db.update_invoice(invoice["id"], status="sent", hosted_invoice_url=si.hosted_invoice_url)
    return {"invoice_id": invoice["id"], "stripe_invoice_id": si.id,
            "amount_cents": invoice["amount_cents"], "pay_url": si.hosted_invoice_url}


def send_open_invoices() -> list[dict]:
    """Send every invoice that is still 'open' locally. Errors are reported per invoice."""
    results = []
    for invoice in db.list_invoices(status="open"):
        try:
            results.append(send_invoice(invoice))
        except stripe.StripeError as exc:
            results.append({"invoice_id": invoice["id"], "error": exc.user_message or str(exc)})
    return results


# =============================================================================
# WEBHOOK VERIFICATION
# =============================================================================
def verify_and_parse(payload: bytes, signature_header: str | None) -> dict:
    """
    Verify the Stripe-Signature header against the RAW body with the endpoint
    secret (rejects forged or tampered events and replays older than 5 min).
    Raises ValueError / stripe.SignatureVerificationError on failure.
    The verified payload is returned as a plain dict for easy handling.
    """
    if not config.STRIPE_WEBHOOK_SECRET:
        raise ValueError("STRIPE_WEBHOOK_SECRET is not set")
    stripe.Webhook.construct_event(payload, signature_header, config.STRIPE_WEBHOOK_SECRET)
    return json.loads(payload)


# =============================================================================
# WEBHOOK HANDLING
# =============================================================================
def handle_event(event: dict) -> str:
    """Route a verified Stripe event. Returns a short outcome string for logging."""
    event_type = event.get("type")
    obj = event.get("data", {}).get("object", {})

    if event_type == "invoice.paid":
        return handle_invoice_paid(obj)
    if event_type == "invoice.payment_failed":
        return handle_payment_failed(obj)
    if event_type == "charge.refunded":
        return handle_refund(obj)
    if event_type == "charge.dispute.created":
        return handle_dispute(obj)
    return f"ignored {event_type}"


def _payment_details(stripe_invoice_id: str) -> dict:
    """
    Find the PaymentIntent, Charge and Stripe fee behind a paid invoice.
    Current Stripe API versions link invoices to payments via InvoicePayment;
    the fee lives on the charge's balance transaction.
    """
    details = {"payment_intent_id": None, "charge_id": None, "fee_cents": 0}
    payments = stripe.InvoicePayment.list(invoice=stripe_invoice_id, limit=1)
    if not payments.data:
        return details  # e.g. marked paid out-of-band: no Stripe fee

    payment = payments.data[0].payment
    pi_id = _id(getattr(payment, "payment_intent", None))
    charge_id = _id(getattr(payment, "charge", None))

    if pi_id:
        pi = stripe.PaymentIntent.retrieve(pi_id, expand=["latest_charge.balance_transaction"])
        charge = pi.latest_charge
    elif charge_id:
        charge = stripe.Charge.retrieve(charge_id, expand=["balance_transaction"])
    else:
        return details

    details["payment_intent_id"] = pi_id
    details["charge_id"] = _id(charge)
    balance_txn = getattr(charge, "balance_transaction", None) if charge else None
    if balance_txn is not None and not isinstance(balance_txn, str):
        details["fee_cents"] = int(balance_txn.fee)
    return details


def handle_invoice_paid(stripe_invoice: dict) -> str:
    """invoice.paid -> mark paid (once), record the Stripe fee, book it in QuickBooks."""
    qbo_invoice_id = (stripe_invoice.get("metadata") or {}).get("qbo_invoice_id")
    if not qbo_invoice_id:
        return "ignored: invoice not created by this app"
    invoice = db.get_invoice_by_qbo_id(qbo_invoice_id)
    if not invoice:
        return f"ignored: unknown QuickBooks invoice {qbo_invoice_id}"
    if invoice["status"] in ("paid", "refunded"):
        return "already paid"

    # Look up fee/charge. A lookup failure must not lose the payment, so the
    # invoice is still marked paid and the fee simply stays 0.
    try:
        _configure()
        details = _payment_details(stripe_invoice["id"])
    except Exception as exc:  # noqa: BLE001 - deliberately broad: never drop a payment
        log.warning("Fee lookup failed for %s: %s", stripe_invoice["id"], exc)
        details = {"payment_intent_id": None, "charge_id": None, "fee_cents": 0}

    if not db.mark_invoice_paid(
        invoice["id"],
        stripe_invoice_id=stripe_invoice["id"],
        stripe_payment_intent_id=details["payment_intent_id"],
        stripe_charge_id=details["charge_id"],
        fee_cents=details["fee_cents"],
    ):
        return "already paid"

    # Book in QuickBooks. If QBO is down, the payment is NOT lost: it's flagged
    # as an exception and POST /qbo/rebook retries it later.
    try:
        paid = db.get_invoice(invoice["id"])
        db.update_invoice(invoice["id"], qbo_payment_id=qbo.record_invoice_payment(paid))
        return "paid and booked"
    except qbo.QBOError as exc:
        db.add_exception("in", invoice["id"], "QBO_BOOKING_FAILED",
                         reason=f"Payment received but not booked in QuickBooks: {exc}",
                         amount_cents=invoice["amount_cents"])
        return "paid, booking failed"


def handle_payment_failed(stripe_invoice: dict) -> str:
    """invoice.payment_failed -> invoice stays open/collectible, exception raised."""
    qbo_invoice_id = (stripe_invoice.get("metadata") or {}).get("qbo_invoice_id")
    invoice = db.get_invoice_by_qbo_id(qbo_invoice_id) if qbo_invoice_id else None
    ref = invoice["id"] if invoice else stripe_invoice.get("id", "unknown")
    attempts = stripe_invoice.get("attempt_count") or 1
    db.add_exception(
        "in", ref, "card_failed",
        reason=f"Payment attempt failed for {stripe_invoice.get('customer_name') or 'customer'} "
               f"(attempt {attempts}).",
        amount_cents=stripe_invoice.get("amount_due"),
    )
    return "payment failure recorded"


def handle_refund(charge: dict) -> str:
    """charge.refunded -> track refunded amount; fully refunded invoices change status."""
    invoice = db.find_invoice_by_stripe_payment(charge.get("id"), _id(charge.get("payment_intent")))
    refunded = int(charge.get("amount_refunded") or 0)
    if invoice:
        fields = {"refunded_cents": refunded}
        if refunded >= invoice["amount_cents"]:
            fields["status"] = "refunded"
        db.update_invoice(invoice["id"], **fields)
    db.add_exception(
        "in", invoice["id"] if invoice else charge.get("id", "unknown"), "refund",
        reason=f"${refunded / 100:,.2f} refunded to the customer.",
        amount_cents=refunded,
    )
    return "refund recorded"


def handle_dispute(dispute: dict) -> str:
    """charge.dispute.created -> exception with the hard evidence deadline."""
    invoice = db.find_invoice_by_stripe_payment(_id(dispute.get("charge")),
                                                _id(dispute.get("payment_intent")))
    due_by = (dispute.get("evidence_details") or {}).get("due_by")
    deadline = (datetime.fromtimestamp(due_by, tz=timezone.utc).strftime("%Y-%m-%d")
                if due_by else "the deadline shown in Stripe")
    db.add_exception(
        "in", invoice["id"] if invoice else dispute.get("id", "unknown"), "dispute",
        reason=f"Customer disputed the charge (reason: {dispute.get('reason', 'unknown')}).",
        next_step=f"Gather evidence (invoice, contract, proof of delivery) and respond in "
                  f"Stripe by {deadline}.",
        amount_cents=dispute.get("amount"),
    )
    return "dispute recorded"
