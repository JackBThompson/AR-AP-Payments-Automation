"""
tests/test_core.py
=============================================================================
WHAT THIS FILE IS
    Automated proof of the controls a payments engineer or finance buyer will
    ask about. Each test drives the REAL FastAPI app and the REAL SQLite rules;
    only the outside world (Modern Treasury, Stripe, QuickBooks) is replaced by
    small fakes, so no API keys or internet are needed.

WHAT IS PROVEN
    Controls (money out)
      1. A maker cannot approve their own bill (409, no payment created)
      2. A bill cannot be approved twice (only one payment order is ever sent)
      3. The database itself refuses a second live payment for one bill
      4. A vendor whose bank details just changed is held (409 + exception)
      5. ACH below the wire threshold, wire above it
    Webhooks
      6. A duplicate Modern Treasury webhook is processed only once
      7. A duplicate Stripe webhook is processed only once
      8. Forged webhooks are rejected (Stripe 400, Modern Treasury 401)
      9. Out-of-order events can't move a completed payment backwards
    Failure handling
     10. A returned ACH (R03) voids the booking, reopens the bill and raises an
         exception with the return code and next step
     11. A failed card payment lands in /exceptions; the cash summary adds up

HOW TO RUN (from the project root)
    pytest -q              # quick
    pytest -v              # one line per test, good for screenshots / the demo
    pytest -v -k webhook   # only the webhook tests
=============================================================================
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import config, db, main, mt_out, qbo, stripe_in

MT_KEY = "test_mt_webhook_key"
STRIPE_SECRET = "whsec_test_secret"


# =============================================================================
# FAKES: stand-ins for the provider SDKs, recording every call
# =============================================================================
class FakePaymentOrders:
    """Mimics modern_treasury's payment_orders resource."""

    def __init__(self):
        self.created: list[dict] = []
        self.status: dict[str, str] = {}

    def create(self, **kwargs):
        po_id = f"po_{len(self.created) + 1}"
        self.created.append(kwargs)
        self.status[po_id] = "approved"
        return SimpleNamespace(id=po_id, status="approved")

    def retrieve(self, po_id):
        return SimpleNamespace(id=po_id, status=self.status[po_id])


class FakeMT:
    def __init__(self):
        self.payment_orders = FakePaymentOrders()
        self.return_code = "R03"
        self.returns = SimpleNamespace(list=lambda **_: [
            SimpleNamespace(code=self.return_code, reason="No account/unable to locate account")])


@pytest.fixture()
def fake_mt(monkeypatch):
    fake = FakeMT()
    monkeypatch.setattr(mt_out, "get_client", lambda: fake)
    return fake


@pytest.fixture()
def qbo_calls(monkeypatch):
    """Replace QuickBooks booking with recorders."""
    calls = {"invoice": [], "bill": [], "void": []}
    monkeypatch.setattr(qbo, "record_invoice_payment",
                        lambda inv: calls["invoice"].append(inv["id"]) or "QBO-P-1")
    monkeypatch.setattr(qbo, "record_bill_payment",
                        lambda pay, bill_qbo, ven_qbo: calls["bill"].append(pay["bill_id"]) or "QBO-BP-1")
    monkeypatch.setattr(qbo, "reverse_bill_payment", lambda bp_id: calls["void"].append(bp_id))
    return calls


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Fresh database and fake secrets for every test; real .env is never touched."""
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(config, "MT_WEBHOOK_KEY", MT_KEY)
    monkeypatch.setattr(config, "MT_INTERNAL_ACCOUNT_ID", "ia_test")
    monkeypatch.setattr(config, "STRIPE_WEBHOOK_SECRET", STRIPE_SECRET)
    monkeypatch.setattr(config, "STRIPE_SECRET_KEY", "sk_test_fake")
    with TestClient(main.app) as c:     # runs the startup hook -> init_db()
        yield c


# =============================================================================
# HELPERS
# =============================================================================
def make_bill(amount_cents=125_000, bill_qbo="100", vendor_qbo="200", changed_bank=False) -> str:
    vendor_id = db.upsert_vendor(vendor_qbo, "Acme Supply")
    db.update_vendor(vendor_id, mt_counterparty_id="cp_1", mt_account_id="ea_1", account_last4="6789")
    if changed_bank:
        db.update_vendor(vendor_id, bank_changed_at=db.now())
    return db.upsert_bill(bill_qbo, vendor_id, "B-1", amount_cents, "2026-12-31")


def submit_and_approve(client, bill_id, maker="alice", checker="bob"):
    assert client.post(f"/bills/{bill_id}/submit", headers={"X-User": maker}).status_code == 200
    return client.post(f"/bills/{bill_id}/approve", headers={"X-User": checker})


def mt_webhook(client, po_id, event="completed", event_id=None):
    body = json.dumps({"event": event, "data": {"id": po_id, "object": "payment_order"}}).encode()
    headers = {"X-Signature": hmac.new(MT_KEY.encode(), body, hashlib.sha256).hexdigest(),
               "X-Topic": "payment_order", "Content-Type": "application/json"}
    if event_id:
        headers["X-Event-ID"] = event_id
    return client.post("/webhooks/mt", content=body, headers=headers)


def stripe_webhook(client, event: dict, secret=STRIPE_SECRET):
    """Sign exactly the way Stripe does: v1 = HMAC-SHA256(secret, f'{t}.{payload}')."""
    payload = json.dumps(event)
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.{payload}".encode(), hashlib.sha256).hexdigest()
    return client.post("/webhooks/stripe", content=payload,
                       headers={"Stripe-Signature": f"t={ts},v1={sig}",
                                "Content-Type": "application/json"})


# =============================================================================
# 1-5: MONEY-OUT CONTROLS
# =============================================================================
def test_maker_cannot_approve_own_bill(client, fake_mt):
    bill_id = make_bill()
    resp = submit_and_approve(client, bill_id, maker="alice", checker="alice")

    assert resp.status_code == 409
    assert "differ" in resp.json()["detail"]
    assert fake_mt.payment_orders.created == []           # no money moved
    assert db.get_bill(bill_id)["status"] == "submitted"


def test_bill_cannot_be_approved_twice(client, fake_mt):
    bill_id = make_bill()
    first = submit_and_approve(client, bill_id)
    second = client.post(f"/bills/{bill_id}/approve", headers={"X-User": "carol"})

    assert first.status_code == 200
    assert second.status_code == 409
    assert len(fake_mt.payment_orders.created) == 1       # exactly one payment order
    key = fake_mt.payment_orders.created[0]["idempotency_key"]
    assert key == f"bill-{bill_id}-attempt-1"


def test_database_blocks_second_live_payment(client):
    bill_id = make_bill()
    db.insert_payment(bill_id, 1, "k1", "ach", 125_000, "pending", "alice", "bob")
    with pytest.raises(db.DuplicatePaymentError):
        db.insert_payment(bill_id, 2, "k2", "ach", 125_000, "pending", "alice", "bob")


def test_vendor_with_recent_bank_change_is_held(client, fake_mt):
    bill_id = make_bill(changed_bank=True)
    resp = submit_and_approve(client, bill_id)

    assert resp.status_code == 409
    assert "hold" in resp.json()["detail"]
    assert fake_mt.payment_orders.created == []
    codes = [e["code"] for e in client.get("/exceptions").json()["items"]]
    assert "VENDOR_HOLD" in codes


@pytest.mark.parametrize("amount_cents, rail", [(2_500_000, "ach"), (2_500_001, "wire")])
def test_ach_below_threshold_wire_above(client, fake_mt, amount_cents, rail):
    bill_id = make_bill(amount_cents=amount_cents)
    resp = submit_and_approve(client, bill_id)

    assert resp.json()["rail"] == rail
    assert fake_mt.payment_orders.created[0]["type"] == rail
    assert fake_mt.payment_orders.created[0]["amount"] == amount_cents   # integer cents, untouched


# =============================================================================
# 6-9: WEBHOOKS
# =============================================================================
def test_duplicate_mt_webhook_processed_once(client, fake_mt, qbo_calls):
    bill_id = make_bill()
    po_id = submit_and_approve(client, bill_id).json()["mt_payment_order_id"]
    fake_mt.payment_orders.status[po_id] = "completed"

    first = mt_webhook(client, po_id, event_id="evt_1")
    second = mt_webhook(client, po_id, event_id="evt_1")   # provider retry, same event

    assert first.json()["outcome"] == "completed and booked"
    assert second.json()["duplicate"] is True
    assert qbo_calls["bill"] == [bill_id]                   # booked exactly once
    assert db.get_bill(bill_id)["status"] == "paid"


def test_duplicate_stripe_webhook_processed_once(client, qbo_calls, monkeypatch):
    db.upsert_invoice("900", "C1", "Northwind", "ap@northwind.example", "1001", 50_000)
    monkeypatch.setattr(stripe_in, "_payment_details", lambda _id: {
        "payment_intent_id": "pi_1", "charge_id": "ch_1", "fee_cents": 1_480})
    event = {"id": "evt_stripe_1", "type": "invoice.paid",
             "data": {"object": {"id": "in_1", "metadata": {"qbo_invoice_id": "900"}}}}

    first = stripe_webhook(client, event)
    second = stripe_webhook(client, event)

    assert first.json()["outcome"] == "paid and booked"
    assert second.json()["duplicate"] is True
    assert qbo_calls["invoice"] == ["INV-900"]
    inv = db.get_invoice("INV-900")
    assert inv["status"] == "paid" and inv["fee_cents"] == 1_480


def test_forged_webhooks_are_rejected(client):
    event = {"id": "evt_x", "type": "invoice.paid", "data": {"object": {}}}
    assert stripe_webhook(client, event, secret="whsec_wrong").status_code == 400

    body = b'{"event": "completed", "data": {"id": "po_1"}}'
    resp = client.post("/webhooks/mt", content=body, headers={"X-Signature": "0" * 64})
    assert resp.status_code == 401


def test_out_of_order_event_cannot_regress_payment(client, fake_mt, qbo_calls):
    bill_id = make_bill()
    po_id = submit_and_approve(client, bill_id).json()["mt_payment_order_id"]
    fake_mt.payment_orders.status[po_id] = "completed"
    mt_webhook(client, po_id, event="completed", event_id="evt_a")

    # A stale "processing" event arrives late; the API still says "completed".
    late = mt_webhook(client, po_id, event="processing", event_id="evt_b")

    assert late.json()["outcome"] == "no change (completed)"
    assert db.list_payments(bill_id)[0]["status"] == "completed"


# =============================================================================
# 10-11: FAILURE HANDLING AND REPORTING
# =============================================================================
def test_returned_ach_reopens_bill_and_raises_exception(client, fake_mt, qbo_calls):
    bill_id = make_bill()
    po_id = submit_and_approve(client, bill_id).json()["mt_payment_order_id"]

    # Completes and is booked, then the receiving bank returns it (R03).
    fake_mt.payment_orders.status[po_id] = "completed"
    mt_webhook(client, po_id, event_id="evt_c")
    fake_mt.payment_orders.status[po_id] = "returned"
    resp = mt_webhook(client, po_id, event="returned", event_id="evt_r")

    assert resp.json()["outcome"] == "returned (R03), bill reopened"
    assert qbo_calls["void"] == ["QBO-BP-1"]                  # booking reversed
    bill = db.get_bill(bill_id)
    assert bill["status"] == "open" and bill["approved_by"] is None
    payment = db.list_payments(bill_id)[0]
    assert payment["status"] == "returned" and payment["return_code"] == "R03"
    exc = [e for e in client.get("/exceptions").json()["items"] if e["code"] == "R03"][0]
    assert "phone" in exc["next_step"]

    # Fixed and paid again: a NEW attempt with a NEW idempotency key is allowed.
    resp = submit_and_approve(client, bill_id, maker="alice", checker="bob")
    assert resp.status_code == 200
    assert fake_mt.payment_orders.created[-1]["idempotency_key"] == f"bill-{bill_id}-attempt-2"


def test_failed_card_lands_in_exceptions_and_cash_summary_adds_up(client, qbo_calls, monkeypatch):
    db.upsert_invoice("901", "C2", "Contoso", "ap@contoso.example", "1002", 100_000)
    db.upsert_invoice("902", "C3", "Fabrikam", "ap@fabrikam.example", "1003", 40_000)
    monkeypatch.setattr(stripe_in, "_payment_details", lambda _id: {
        "payment_intent_id": "pi_2", "charge_id": "ch_2", "fee_cents": 2_930})

    stripe_webhook(client, {"id": "evt_p", "type": "invoice.paid",
                            "data": {"object": {"id": "in_2", "metadata": {"qbo_invoice_id": "901"}}}})
    stripe_webhook(client, {"id": "evt_f", "type": "invoice.payment_failed",
                            "data": {"object": {"id": "in_3", "amount_due": 40_000,
                                                "metadata": {"qbo_invoice_id": "902"}}}})

    items = client.get("/exceptions").json()["items"]
    assert any(e["code"] == "card_failed" and e["ref_id"] == "INV-902" for e in items)

    summary = client.get("/cash-summary").json()
    assert summary["collected_cents"] == 100_000
    assert summary["fees_cents"] == 2_930
    assert summary["net_cents"] == 97_070
    assert summary["formatted"]["net"] == "$970.70"
