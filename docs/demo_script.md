<!--
docs/demo_script.md
WHAT THIS FILE IS: a consistent 5-minute demo, as a time / show / say table, from the
customer's problem through money in, money out, the AI assistant and ROI.
HOW TO USE IT: before recording, run `python scripts/reset_demo.py` (and the sandbox
setup in README section 10) so every take starts clean. Rehearse twice: this version for
executives, and a 15-minute version that opens the code for engineers (see bottom).
-->

# 5-minute demo script

**Before you start:** API running, `stripe listen` running, ngrok running, browser tabs open on `/docs`, the Stripe dashboard, the Modern Treasury dashboard, QuickBooks sandbox, and Claude Desktop. Three bills synced: one normal vendor, one return-test vendor (account 10003), one vendor whose bank details you changed today.

| Time | Show | Say |
|---|---|---|
| 0:00–0:40 | `docs/discovery_brief.md` | "Meridian sends 400 invoices and pays 600 bills a month. Today, both teams key everything into a bank portal and QuickBooks by hand, and failures surface days later. They paid one invoice twice last quarter and nearly paid a fraudster. No technology yet: that's the problem." |
| 0:40–1:20 | `docs/architecture.md` diagram | "Money in on the left through Stripe, money out on the right through Modern Treasury, QuickBooks on top as the system of record, one reconciliation underneath. Red is every way it can fail, and each red box lands in one exceptions list." |
| 1:20–2:20 | `POST /invoices/send` → hosted invoice page → pay with 4242… → QuickBooks invoice | "QuickBooks invoice becomes a Stripe invoice with the QuickBooks ID in metadata. Customer pays, Stripe sends a signed webhook, and seconds later it's booked in QuickBooks with the Stripe fee. Now a declined card (0341)…" → `GET /exceptions` "…it's in the exceptions list the same day with what to do next." |
| 2:20–3:30 | `/docs`: submit as alice, approve as alice (409), approve as bob → Modern Treasury dashboard | "Maker-checker: alice can't approve her own bill. Bob approves; one ACH payment order, with an idempotency key so a retry can never pay twice. This one completes and is booked. This vendor's account returns R03: nothing stays booked, the bill reopens, and here's the exception with the code. And this vendor changed bank details today: held. That's the business-email-compromise control." |
| 3:30–4:15 | Claude Desktop | Ask: *"Which payments failed or were returned this week, and what should we do?"* Then: *"Approve BILL-…"* → "It can't. The AI explains and recommends; people approve. That's on purpose." |
| 4:15–5:00 | `GET /cash-summary`, README ROI section | "Cash in, fees, cash out, net, in one call. At their volumes that's about 90 hours a month back, roughly $49K a year, before counting fewer double payments. Next for Meridian: prenote verification instead of a time-based hold, and same-day ACH." |

## Backup plan

- Record a clean take the day before. If a sandbox is down live, switch to the recording.
- Offline fallback: `python scripts/reset_demo.py --seed` shows reports, exceptions, self-approval and vendor-hold blocks with no external accounts.
- `pytest -v` on screen proves the controls in 2 seconds.

## 15-minute technical version (for engineers)

1. `app/main.py` webhook route: raw body → signature → `claim_webhook` → process → release on crash.
2. `app/mt_out.py` `approve_bill`: the three layers against double payment.
3. `sql/schema.sql`: integer cents, the partial unique index, the maker ≠ checker CHECK.
4. `app/mt_out.py` `handle_event`: why the payment order is re-fetched (out-of-order events).
5. `sql/reports.sql`: the cash summary CTEs and why "sent" isn't "paid out".
6. `tests/test_core.py`: run it, walk through the return/reopen test.
