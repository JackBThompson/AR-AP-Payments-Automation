"""
scripts/reset_demo.py
=============================================================================
WHAT THIS FILE IS
    One command that resets the local database so every demo starts clean.
    With --seed it also loads realistic FAKE data, so you (or a reviewer) can
    explore the API, the reports and the AI assistant without any Stripe,
    Modern Treasury or QuickBooks accounts.

WHAT --seed CREATES (all fictional, nothing is sent anywhere)
    Money in:  4 customer invoices - 2 paid (with Stripe fees), 1 sent and
               unpaid with a failed card, 1 paid then disputed
    Money out: 5 vendors and 6 bills - 1 paid by ACH, 1 returned R03 (bill
               reopened), 1 large bill that would go by wire, 1 vendor whose
               bank details changed today (on hold), the rest open

HOW TO TEST IT YOURSELF
    python scripts/reset_demo.py --seed
    uvicorn app.main:app --reload
    curl localhost:8000/cash-summary          # $ collected, fees, paid out, net
    curl localhost:8000/exceptions            # card failure, dispute, R03 return
    curl -X POST localhost:8000/bills/BILL-DEMO-4/submit  -H "X-User: alice"
    curl -X POST localhost:8000/bills/BILL-DEMO-4/approve -H "X-User: alice"  # 409 self-approval
    curl -X POST localhost:8000/bills/BILL-DEMO-4/approve -H "X-User: bob"    # 409 vendor on hold
    (Approving a bill for a vendor that is NOT on hold needs real Modern
    Treasury sandbox keys; without them the API answers 503 "Fill in .env".)

    python scripts/reset_demo.py          # wipe only, no seed
=============================================================================
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app import config, db  # noqa: E402


# -----------------------------------------------------------------------------
# Wipe: delete the SQLite file (and its WAL/journal companions) and recreate.
# The QuickBooks token file is deliberately left alone.
# -----------------------------------------------------------------------------
def wipe() -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = Path(str(config.DB_PATH) + suffix)
        if path.exists():
            path.unlink()
    db.init_db()


# -----------------------------------------------------------------------------
# Seed: money in. Uses the same helpers the real sync and webhooks use, so the
# seeded rows are exactly what the live flow would produce.
# -----------------------------------------------------------------------------
def seed_money_in() -> None:
    customers = [
        ("DEMO-1", "C1", "Northwind Traders", "ap@northwind.example", "1001", 1_250_000),
        ("DEMO-2", "C2", "Contoso Health", "billing@contoso.example", "1002", 482_500),
        ("DEMO-3", "C3", "Fabrikam Logistics", "pay@fabrikam.example", "1003", 97_500),
        ("DEMO-4", "C4", "Tailspin Studios", "finance@tailspin.example", "1004", 215_000),
    ]
    for qbo_id, cust_id, name, email, doc, cents in customers:
        db.upsert_invoice(qbo_id, cust_id, name, email, doc, cents)

    # Two paid invoices with realistic card fees (2.9% + 30c)
    for inv_id, fee in (("INV-DEMO-1", 36_280), ("INV-DEMO-2", 14_023)):
        db.update_invoice(inv_id, status="sent", stripe_invoice_id=f"in_demo_{inv_id[-1]}")
        db.mark_invoice_paid(inv_id, fee_cents=fee, stripe_charge_id=f"ch_demo_{inv_id[-1]}",
                             qbo_payment_id=f"QBO-PMT-{inv_id[-1]}")

    # One sent but the card failed -> still collectible, exception raised
    db.update_invoice("INV-DEMO-3", status="sent", stripe_invoice_id="in_demo_3",
                      hosted_invoice_url="https://invoice.stripe.com/i/demo_3")
    db.add_exception("in", "INV-DEMO-3", "card_failed",
                     reason="Payment attempt failed for Fabrikam Logistics (attempt 1).",
                     amount_cents=97_500)

    # One paid, then disputed by the customer's bank
    db.update_invoice("INV-DEMO-4", status="sent", stripe_invoice_id="in_demo_4")
    db.mark_invoice_paid("INV-DEMO-4", fee_cents=6_265, stripe_charge_id="ch_demo_4",
                         qbo_payment_id="QBO-PMT-4")
    db.add_exception("in", "INV-DEMO-4", "dispute",
                     reason="Customer disputed the charge (reason: product_not_received).",
                     next_step="Gather evidence (invoice, contract, proof of delivery) and "
                               "respond in Stripe by the deadline shown in Stripe.",
                     amount_cents=215_000)


# -----------------------------------------------------------------------------
# Seed: money out. Vendors get fake MT IDs and last-4 only (never full numbers).
# -----------------------------------------------------------------------------
def seed_money_out() -> None:
    vendors = [
        ("DEMO-1", "Acme Office Supply", "6789"),
        ("DEMO-2", "Hicks Hardware", "0003"),          # R03 return-test vendor
        ("DEMO-3", "Brightline Cloud Hosting", "4321"),
        ("DEMO-4", "Pacific Freight Co", "5555"),      # bank changed today -> on hold
        ("DEMO-5", "Summit Legal LLP", "8080"),
    ]
    for qbo_id, name, last4 in vendors:
        vid = db.upsert_vendor(qbo_id, name, f"ap@{name.split()[0].lower()}.example")
        db.update_vendor(vid, mt_counterparty_id=f"cp_demo_{qbo_id}",
                         mt_account_id=f"ea_demo_{qbo_id}", account_last4=last4)
    db.update_vendor("VEN-DEMO-4", bank_changed_at=db.now())

    bills = [
        ("DEMO-1", "VEN-DEMO-1", "B-2001", 184_250),
        ("DEMO-2", "VEN-DEMO-2", "B-2002", 312_000),
        ("DEMO-3", "VEN-DEMO-3", "B-2003", 4_150_000),   # > $25k -> wire
        ("DEMO-4", "VEN-DEMO-4", "B-2004", 760_000),
        ("DEMO-5", "VEN-DEMO-5", "B-2005", 1_200_000),
        ("DEMO-6", "VEN-DEMO-1", "B-2006", 45_900),
    ]
    for qbo_id, vendor_id, doc, cents in bills:
        db.upsert_bill(qbo_id, vendor_id, doc, cents, "2026-12-31")

    # BILL-DEMO-1: full happy path -> submitted, approved, ACH completed, booked
    db.transition_bill("BILL-DEMO-1", "open", "submitted", submitted_by="alice", submitted_at=db.now())
    db.transition_bill("BILL-DEMO-1", "submitted", "approved", approved_by="bob", approved_at=db.now())
    pid = db.insert_payment("BILL-DEMO-1", 1, "bill-BILL-DEMO-1-attempt-1", "ach", 184_250,
                            "completed", "alice", "bob", "po_demo_1")
    db.update_payment(pid, completed_at=db.now(), qbo_bill_payment_id="QBO-BP-1")
    db.transition_bill("BILL-DEMO-1", "approved", "paid")

    # BILL-DEMO-2: ACH returned R03 -> bill reopened, exception raised
    db.transition_bill("BILL-DEMO-2", "open", "submitted", submitted_by="alice", submitted_at=db.now())
    db.transition_bill("BILL-DEMO-2", "submitted", "approved", approved_by="bob", approved_at=db.now())
    pid = db.insert_payment("BILL-DEMO-2", 1, "bill-BILL-DEMO-2-attempt-1", "ach", 312_000,
                            "returned", "alice", "bob", "po_demo_2")
    db.update_payment(pid, return_code="R03", return_reason="No account/unable to locate account")
    db.reopen_bill("BILL-DEMO-2")
    db.add_exception("out", "BILL-DEMO-2", "R03",
                     reason="Hicks Hardware: No account / unable to locate account.",
                     amount_cents=312_000)


def main() -> int:
    parser = argparse.ArgumentParser(description="Reset the local demo database.")
    parser.add_argument("--seed", action="store_true", help="load fictional demo data")
    args = parser.parse_args()

    wipe()
    print(f"Database reset: {config.DB_PATH}")
    if args.seed:
        seed_money_in()
        seed_money_out()
        summary = db.report("cash_summary")[0]
        print(f"Seeded demo data. Net cash: ${summary['net_cents'] / 100:,.2f}, "
              f"open exceptions: {len(db.report('open_exceptions'))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
