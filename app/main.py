"""
app/main.py
=============================================================================
WHAT THIS FILE IS
    The entry point that ties every module together: one FastAPI application
    exposing
      * QuickBooks OAuth routes ....... /qbo/connect, /qbo/callback, /qbo/rebook
      * your own REST API ............. sync, invoices, vendors, bills,
                                        submit/approve, payments, reports
      * two webhook receivers ......... /webhooks/stripe and /webhooks/mt
    FastAPI generates interactive API docs automatically at /docs.

HOW THE LAYERS FIT
    main.py  (HTTP: validation, status codes, routing - no business logic)
      -> stripe_in.py / mt_out.py / qbo.py  (business rules + provider calls)
        -> db.py  (the only module that touches SQLite)

ERROR CONVENTIONS
    400 bad Stripe signature  | 401 bad Modern Treasury signature
    404 not found             | 409 business-rule conflict (already approved,
    502 provider rejected     |     same maker and checker, vendor on hold)
    503 a provider isn't configured in .env yet

WEBHOOK PATTERN (both providers)
    1. read the RAW body (signatures are computed over raw bytes)
    2. verify the signature           -> reject forgeries
    3. claim the event ID             -> skip duplicates
    4. process; on crash, un-claim and return 500 so the provider retries

HOW TO TEST IT YOURSELF
    No API keys needed (offline demo data):
        python scripts/reset_demo.py --seed
        uvicorn app.main:app --reload
        open http://localhost:8000/docs           # click "Try it out" on any route
        curl localhost:8000/health
        curl localhost:8000/bills
        curl -X POST localhost:8000/bills/BILL-DEMO-1/submit -H "X-User: alice"
        curl -X POST localhost:8000/bills/BILL-DEMO-1/approve -H "X-User: alice"   # 409
        curl localhost:8000/cash-summary
        curl localhost:8000/exceptions
    Full sandbox flow: see README section 10.
=============================================================================
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager

import stripe
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app import config, db, mt_out, qbo, stripe_in

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("arap.api")


# =============================================================================
# APP SETUP: create tables on startup, describe the API for /docs
# =============================================================================
@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    log.info("Database ready at %s", config.DB_PATH)
    yield


app = FastAPI(
    title="AR/AP Payments Automation",
    version="1.0.0",
    description=(
        "Money in through **Stripe**, money out through **Modern Treasury**, every payment "
        "booked in **QuickBooks**, and one view of what came in, what went out and what's "
        "stuck. Sandbox/test mode only: no real money moves."
    ),
    lifespan=lifespan,
    openapi_tags=[
        {"name": "QuickBooks", "description": "OAuth connection, sync and booking retries"},
        {"name": "Money in", "description": "Customer invoices collected through Stripe"},
        {"name": "Money out", "description": "Vendor bills paid by ACH/wire through Modern Treasury"},
        {"name": "Reports", "description": "Cash summary, exceptions and stuck payments"},
        {"name": "Webhooks", "description": "Signature-verified provider callbacks"},
    ],
)


# =============================================================================
# ERROR MAPPING: business exceptions -> clean HTTP responses
# =============================================================================
@app.exception_handler(mt_out.ApprovalError)
async def _approval_error(_: Request, exc: mt_out.ApprovalError):
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.exception_handler(qbo.QBONotConnected)
async def _qbo_not_connected(_: Request, exc: qbo.QBONotConnected):
    return JSONResponse(status_code=409, content={"detail": str(exc), "fix": "/qbo/connect"})


@app.exception_handler(qbo.QBOError)
async def _qbo_error(_: Request, exc: qbo.QBOError):
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(mt_out.MTConfigError)
@app.exception_handler(stripe_in.StripeConfigError)
async def _not_configured(_: Request, exc: Exception):
    return JSONResponse(status_code=503, content={"detail": str(exc), "fix": "Fill in .env"})


# =============================================================================
# SMALL HELPERS
# =============================================================================
def usd(cents: int | None) -> str:
    """12500 -> '$125.00' (display only; storage stays in integer cents)."""
    cents = cents or 0
    sign = "-" if cents < 0 else ""
    return f"{sign}${abs(cents) / 100:,.2f}"


class BankAccountIn(BaseModel):
    """Request body for setting/changing a vendor's bank account."""
    routing_number: str = Field(..., pattern=r"^\d{9}$", examples=["021000021"])
    account_number: str = Field(..., pattern=r"^\d{4,17}$", examples=["123456789"])
    account_type: str = Field("checking", pattern=r"^(checking|savings)$")


# =============================================================================
# GENERAL
# =============================================================================
@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")


@app.get("/health", tags=["Reports"], summary="Service status and which providers are configured")
def health():
    return {
        "status": "ok",
        "quickbooks_connected": qbo.is_connected(),
        "stripe_configured": bool(config.STRIPE_SECRET_KEY),
        "modern_treasury_configured": bool(config.MT_API_KEY and config.MT_ORG_ID),
        "settings": config.summary(),
    }


# =============================================================================
# QUICKBOOKS (system of record)
# =============================================================================
@app.get("/qbo/connect", tags=["QuickBooks"], summary="Start OAuth: redirect to Intuit consent page")
def qbo_connect():
    return RedirectResponse(qbo.connect_url())


@app.get("/qbo/callback", tags=["QuickBooks"], summary="OAuth redirect target (Intuit calls this)")
def qbo_callback(code: str, realmId: str, state: str):  # noqa: N803 - Intuit's parameter name
    return qbo.handle_callback(code, realmId, state)


@app.post("/sync/quickbooks", tags=["QuickBooks"], summary="Pull open invoices, vendors and bills")
def sync_quickbooks():
    return qbo.sync_all()


@app.post("/qbo/rebook", tags=["QuickBooks"],
          summary="Retry booking payments that settled while QuickBooks was unavailable")
def qbo_rebook():
    return qbo.rebook_pending()


# =============================================================================
# MONEY IN (Stripe)
# =============================================================================
@app.post("/invoices/send", tags=["Money in"], summary="Send open invoices through Stripe")
def send_invoices():
    results = stripe_in.send_open_invoices()
    return {"sent": len([r for r in results if "pay_url" in r]), "results": results}


@app.get("/invoices", tags=["Money in"], summary="List invoices and their status")
def list_invoices(status: str | None = Query(None, pattern="^(open|sent|paid|refunded)$")):
    rows = db.list_invoices(status)
    for r in rows:
        r["amount"] = usd(r["amount_cents"])
    return rows


# =============================================================================
# MONEY OUT (Modern Treasury)
# =============================================================================
@app.get("/vendors", tags=["Money out"], summary="List vendors (bank details masked to last 4)")
def list_vendors():
    return [
        {**v, "on_hold": db.vendor_on_hold(v)}
        for v in db.list_vendors()
    ]


@app.put("/vendors/{vendor_id}/bank-account", tags=["Money out"],
         summary="Set up a vendor's bank account (a change starts the fraud hold)")
def set_bank_account(vendor_id: str, body: BankAccountIn):
    return mt_out.set_vendor_bank_account(vendor_id, body.routing_number,
                                          body.account_number, body.account_type)


@app.get("/bills", tags=["Money out"], summary="List bills, optionally by status")
def list_bills(status: str | None = Query(None, pattern="^(open|submitted|approved|paid)$")):
    rows = db.list_bills(status)
    for r in rows:
        r["amount"] = usd(r["amount_cents"])
        r["rail_if_approved"] = mt_out.choose_rail(r["amount_cents"])
    return rows


@app.post("/bills/{bill_id}/submit", tags=["Money out"], summary="Maker submits a bill for payment")
def submit_bill(bill_id: str, x_user: str = Header(..., min_length=1, description="Maker's user name")):
    return mt_out.submit_bill(bill_id, x_user)


@app.post("/bills/{bill_id}/approve", tags=["Money out"],
          summary="Checker approves; creates the ACH or wire payment order")
def approve_bill(bill_id: str,
                 x_user: str = Header(..., min_length=1, description="Checker's user name")):
    return mt_out.approve_bill(bill_id, x_user)


@app.get("/payments/{bill_id}", tags=["Money out"], summary="Payment attempts and exceptions for a bill")
def payments_for_bill(bill_id: str):
    bill = db.get_bill(bill_id)
    if not bill:
        raise HTTPException(404, f"Bill {bill_id} not found")
    return {
        "bill": {k: bill[k] for k in ("id", "vendor_name", "doc_number", "amount_cents", "status",
                                      "submitted_by", "approved_by", "approved_at")},
        "amount": usd(bill["amount_cents"]),
        "attempts": db.list_payments(bill_id),
        "exceptions": db.list_exceptions(bill_id),
    }


# =============================================================================
# REPORTS (reconciliation + visibility)
# =============================================================================
@app.get("/cash-summary", tags=["Reports"], summary="Collected, fees, refunds, paid out and net")
def cash_summary(start: str | None = Query(None, description="YYYY-MM-DD, inclusive"),
                 end: str | None = Query(None, description="YYYY-MM-DD, exclusive")):
    row = db.report("cash_summary", start=start, end=end)[0]
    return {
        **row,
        "window": {"start": start or "all time", "end": end or "now"},
        "formatted": {
            "collected": usd(row["collected_cents"]),
            "stripe_fees": usd(row["fees_cents"]),
            "refunded": usd(row["refunded_cents"]),
            "paid_out": usd(row["paid_out_cents"]),
            "in_flight": usd(row["in_flight_cents"]),
            "net": usd(row["net_cents"]),
        },
    }


@app.get("/exceptions", tags=["Reports"], summary="Open failures on both sides, with next steps")
def open_exceptions():
    rows = db.report("open_exceptions")
    for r in rows:
        r["amount"] = usd(r["amount_cents"]) if r["amount_cents"] is not None else None
    return {"count": len(rows), "items": rows}


@app.post("/exceptions/{exception_id}/resolve", tags=["Reports"], summary="Mark an exception handled")
def resolve_exception(exception_id: int, x_user: str = Header(..., min_length=1)):
    if not db.resolve_exception(exception_id, x_user):
        raise HTTPException(404, "Exception not found or already resolved")
    return {"resolved": exception_id, "by": x_user}


@app.get("/reports/stuck", tags=["Reports"], summary="Payments/invoices that should have settled")
def stuck(days: int = Query(config.STUCK_AFTER_DAYS, ge=0, le=90)):
    rows = db.report("stuck_payments", stuck_days=days)
    for r in rows:
        r["amount"] = usd(r["amount_cents"])
    return {"count": len(rows), "items": rows}


# =============================================================================
# WEBHOOKS
# =============================================================================
@app.post("/webhooks/stripe", tags=["Webhooks"], summary="Stripe events (signature-verified)")
async def stripe_webhook(request: Request):
    payload = await request.body()                       # raw bytes: required for the signature
    try:
        event = stripe_in.verify_and_parse(payload, request.headers.get("stripe-signature"))
    except (ValueError, stripe.SignatureVerificationError) as exc:
        log.warning("Rejected Stripe webhook: %s", exc)
        return JSONResponse(status_code=400, content={"detail": "invalid signature"})

    if not db.claim_webhook("stripe", event["id"], event.get("type")):
        return {"ok": True, "duplicate": True}

    try:
        outcome = await run_in_threadpool(stripe_in.handle_event, event)
    except Exception:
        db.release_webhook("stripe", event["id"])          # let Stripe's retry try again
        log.exception("Stripe event %s failed", event["id"])
        return JSONResponse(status_code=500, content={"detail": "processing failed, will retry"})

    log.info("Stripe %s %s -> %s", event.get("type"), event["id"], outcome)
    return {"ok": True, "outcome": outcome}


@app.post("/webhooks/mt", tags=["Webhooks"], summary="Modern Treasury events (signature-verified)")
async def mt_webhook(request: Request):
    raw = await request.body()
    if not mt_out.verify_signature(raw, request.headers.get("x-signature")):
        log.warning("Rejected Modern Treasury webhook: bad signature")
        return JSONResponse(status_code=401, content={"detail": "invalid signature"})

    body = json.loads(raw)
    headers = {k.lower(): v for k, v in request.headers.items()}
    event_id = mt_out.event_id_for(raw, headers, body)
    if not db.claim_webhook("mt", event_id, body.get("event")):
        return {"ok": True, "duplicate": True}

    try:
        outcome = await run_in_threadpool(mt_out.handle_event, body, headers.get("x-topic"))
    except Exception:
        db.release_webhook("mt", event_id)
        log.exception("Modern Treasury event %s failed", event_id)
        return JSONResponse(status_code=500, content={"detail": "processing failed, will retry"})

    log.info("MT %s %s -> %s", body.get("event"), event_id, outcome)
    return {"ok": True, "outcome": outcome}
