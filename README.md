# AR/AP Payments Automation

**Automates both accounts receivable and accounts payable: customers pay invoices through Stripe, approved vendor bills are paid by ACH or wire through Modern Treasury, every payment is booked in QuickBooks, and one report shows what came in, what went out, and what's stuck.**

> 🚧 **Status:** in progress (target completion December 2026). Sections marked *[to be added]* are filled in as each phase ships.

🎥 **Demo video:** *[to be added]* · 📄 **API docs:** `http://localhost:8000/docs` when running

---

## Table of contents
1. [The business problem](#1-the-business-problem)
2. [What this project does](#2-what-this-project-does)
3. [Architecture](#3-architecture)
4. [How it works](#4-how-it-works)
5. [Key design decisions](#5-key-design-decisions)
6. [Failure handling](#6-failure-handling)
7. [Tech stack](#7-tech-stack)
8. [Project structure](#8-project-structure)
9. [API endpoints](#9-api-endpoints)
10. [Running it locally](#10-running-it-locally)
11. [Testing](#11-testing)
12. [Security and controls](#12-security-and-controls)
13. [Business value (ROI)](#13-business-value-roi)
14. [Scope and roadmap](#14-scope-and-roadmap)
15. [About me](#15-about-me)

---

## 1. The business problem

A typical 300-person B2B company sends about **400 customer invoices** and pays about **600 vendor bills** every month. In many finance teams today:

- The **accounts receivable** team checks the bank portal to see which customers paid.
- The **accounts payable** team keys each vendor payment into the bank portal by hand.
- Both teams **update QuickBooks manually**, payment by payment.
- **Failed card payments, disputes and returned ACH payments** are discovered days later, from a bank report.
- Nobody can quickly answer: *"What came in, what went out, and what's stuck?"*

*(Customer scenario is fictional, based on patterns I see onboarding treasury clients.)*

## 2. What this project does

| | Before | After |
|---|---|---|
| **Collecting from customers** | Check the bank portal, update QuickBooks by hand | Stripe invoice is paid → webhook → payment booked in QuickBooks automatically, with Stripe's fee recorded |
| **Paying vendors** | Key each payment into the bank portal | Maker submits, a different checker approves → ACH or wire is sent through Modern Treasury → booked in QuickBooks when it completes |
| **Failures** | Found days later | Failed cards, disputes and ACH returns land in one exceptions list **the same day**, each with a recommended next step |
| **Visibility** | Spreadsheets and portal exports | One cash summary (collected, fees, paid out, net) and a read-only **AI assistant** that answers questions in plain English |

**One-line pitch:** *From invoice to cash and bill to payment, every dollar tracked, reconciled and booked, with every failure caught the same day.*

## 3. Architecture

```mermaid
flowchart LR
    QBO[(QuickBooks Online<br/>invoices · vendors · bills)]

    subgraph IN [Money in]
        Customer([Customer]) -->|pays invoice| Stripe[Stripe]
    end

    subgraph OUT [Money out]
        Maker([Maker]) -->|submit| API
        Checker([Checker]) -->|approve| API
        MT[Modern Treasury] -->|ACH / wire| Vendor([Vendor])
    end

    QBO -->|sync open items| API[FastAPI service]
    API -->|send invoices| Stripe
    Stripe -->|webhooks: paid · failed · disputed| API
    API -->|payment orders| MT
    MT -->|webhooks: completed · returned| API
    API -->|book payments| QBO
    API --> DB[(SQLite<br/>payments · exceptions)]
    DB --> Reports[Cash summary<br/>+ exceptions]
    Reports --> AI[Read-only AI assistant<br/>MCP]
```

*A polished diagram with failure paths highlighted is in [`docs/architecture.md`](docs/architecture.md).*

## 4. How it works

### Money in (Stripe)
1. Open invoices are pulled from QuickBooks.
2. Each one becomes a Stripe invoice. The QuickBooks invoice ID is stored in Stripe metadata, so the two can always be traced to each other.
3. The customer pays on Stripe's hosted invoice page.
4. Stripe sends a webhook. The service verifies its signature, skips it if it's a duplicate, then:
   - **`invoice.paid`** → records the payment against the invoice in QuickBooks and saves Stripe's fee.
   - **`invoice.payment_failed`** → adds an exception: *ask the customer to update their payment method.*
   - **`charge.dispute.created`** → adds an exception: *gather evidence and respond before the deadline.*

### Money out (Modern Treasury)
1. Open bills and vendors are pulled from QuickBooks. Each vendor gets a bank account (counterparty) in Modern Treasury.
2. A **maker** submits a bill; a **different person** (the checker) approves it.
3. On approval, one payment order is created: **ACH by default, wire above $25,000.**
4. Modern Treasury sends webhooks as the payment moves. The service verifies the signature, skips duplicates, **fetches the payment's current status from the API**, then:
   - **Completed** → books the bill payment in QuickBooks; the bill is marked paid.
   - **Returned** (for example R03, *no account found*) → nothing is booked (or the booking is reversed), the bill reopens, and an exception is raised with the return code and next step.

### Reporting and AI
- **`/cash-summary`**: cash collected, Stripe fees, cash paid out, and net.
- **`/exceptions`**: every open failure from both sides, each with a next step.
- **AI assistant**: an MCP server lets an assistant such as Claude answer questions like *"Which payments failed or were returned this week, and what should we do?"* It can read reports but **can never create, approve or send a payment.**

## 5. Key design decisions

| Decision | Why |
|---|---|
| **Money stored as integer cents** | Floating-point math rounds; cents don't. Stripe and Modern Treasury both use integer minor units. |
| **Idempotency keys on every create call** | If a request is retried after a timeout, the provider returns the original result instead of charging or paying twice. |
| **One live payment per bill** (database constraint) | A backstop: even a bug can't create two active payments for the same bill. |
| **Webhook signatures verified** | Rejects forged or tampered events. Stripe uses its SDK check; Modern Treasury uses HMAC-SHA256 of the raw body. |
| **Every webhook ID logged** | Providers retry deliveries, so duplicates are expected. Each event is processed exactly once. |
| **Fetch current state before acting** | Webhooks can arrive late or out of order. The API is the source of truth; the webhook is just the trigger. |
| **Book only when a payment completes** | A sent ACH payment can still be returned, so the books are updated only once it settles. |
| **Maker-checker approval** | No single person can both request and release a payment, a standard finance control. |
| **Hold after a bank-detail change** | A changed bank account is the most common sign of vendor-payment fraud (business email compromise). |
| **Read-only AI** | Moving money needs accountable human approval. The AI explains and recommends; people approve. |

## 6. Failure handling

| What goes wrong | What happens |
|---|---|
| Webhook delivered twice | Logged by ID; the repeat is ignored |
| Webhooks arrive out of order | Current status is fetched from the API before acting |
| Forged webhook | Signature check fails; request rejected (401 / 400) |
| Same bill approved twice | Status check, database constraint and idempotency key all block it |
| Maker tries to approve their own bill | Rejected with 409: *checker must differ from maker* |
| Vendor's bank details recently changed | Payment held; exception raised |
| ACH payment returned (R02, R03…) | Not booked (or reversed), bill reopened, exception with code and next step |
| Customer's card fails | Invoice stays open; exception raised |
| Customer disputes a charge | Exception raised with next step |
| QuickBooks token expires | Refreshed automatically; the rotated refresh token is saved |

## 7. Tech stack

| Area | Technology |
|---|---|
| Language | Python 3.11+ |
| API framework | FastAPI + Uvicorn (auto-generated OpenAPI docs at `/docs`) |
| Money in | Stripe API (test mode), Stripe CLI for local webhooks |
| Money out | Modern Treasury API (sandbox): ACH and wire payment orders |
| ERP | QuickBooks Online API (sandbox), OAuth 2.0 via `intuit-oauth`, `python-quickbooks` |
| Data | SQLite and SQL |
| AI | Model Context Protocol (MCP) Python SDK, used from Claude Desktop |
| Testing | pytest |
| Local webhooks | ngrok (Modern Treasury), Stripe CLI (Stripe) |

Everything runs on free sandbox or test accounts. **No real money moves.**

## 8. Project structure

```
ar-ap-payments-automation/
├── app/
│   ├── config.py          # settings loaded from .env
│   ├── db.py              # SQLite helpers, duplicate-webhook check, exceptions
│   ├── qbo.py             # QuickBooks OAuth, sync, and booking payments
│   ├── stripe_in.py       # money in: invoices and Stripe webhooks
│   ├── mt_out.py          # money out: vendors, approvals, payment orders, MT webhooks
│   └── main.py            # FastAPI endpoints and webhook routes
├── sql/
│   ├── schema.sql         # tables (all money in integer cents)
│   └── reports.sql        # cash summary and open exceptions
├── scripts/
│   └── setup_vendors.py   # gives each vendor a sandbox bank account
├── tests/
│   └── test_core.py       # self-approval blocked, duplicate webhook ignored
├── data/
│   └── vendor_bank_accounts.json   # fake sandbox bank details, incl. return-test vendors
├── docs/
│   ├── discovery_brief.md # the customer problem, written like a real discovery call
│   ├── architecture.md    # detailed diagram
│   └── demo_script.md     # 5-minute demo walkthrough
├── mcp_server.py          # read-only AI assistant tools
├── requirements.txt
├── pyproject.toml
└── .env.example           # template for API keys (never commit .env)
```

## 9. API endpoints

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/qbo/connect` | Connect the QuickBooks sandbox (OAuth) |
| POST | `/sync/quickbooks` | Pull open invoices, vendors and bills |
| POST | `/invoices/send` | Send open invoices through Stripe; returns payment links |
| GET | `/invoices` | List invoices and their status |
| PUT | `/vendors/{id}/bank-account` | Set up a vendor's bank account (or simulate a change) |
| GET | `/bills` | List bills, optionally by status |
| POST | `/bills/{id}/submit` | Maker submits a bill (`X-User` header) |
| POST | `/bills/{id}/approve` | Checker approves; creates the ACH or wire payment |
| GET | `/payments/{bill_id}` | Payment attempts for a bill |
| GET | `/cash-summary` | Collected, fees, paid out, net |
| GET | `/exceptions` | Open failures on both sides, with next steps |
| POST | `/webhooks/stripe` | Stripe events (signature-verified) |
| POST | `/webhooks/mt` | Modern Treasury events (signature-verified) |

Errors use standard status codes: **401** bad key or signature, **404** not found, **409** business-rule conflict (already approved, same maker and checker, vendor on hold).

## 10. Running it locally

### Prerequisites (all free)
- Python 3.11+
- [Stripe](https://dashboard.stripe.com/register) account in test mode, plus the [Stripe CLI](https://docs.stripe.com/stripe-cli)
- [Modern Treasury](https://app.moderntreasury.com/sign_up) sandbox
- [Intuit Developer](https://developer.intuit.com) account with a QuickBooks Online sandbox company and an app using the Accounting scope (redirect URI `http://localhost:8000/qbo/callback`)
- [ngrok](https://ngrok.com) for Modern Treasury webhooks

### Setup
```bash
git clone <repo-url> && cd ar-ap-payments-automation
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # then fill in your sandbox keys
```

### Run
```bash
# Terminal 1: the API
uvicorn app.main:app --reload

# Terminal 2: Stripe webhooks (copy the whsec_... secret it prints into .env)
stripe listen --forward-to localhost:8000/webhooks/stripe

# Terminal 3: Modern Treasury webhooks (add <ngrok-url>/webhooks/mt in the MT dashboard)
ngrok http 8000
```

### Walk through the flow
1. Open `http://localhost:8000/qbo/connect` and approve the sandbox company.
2. `POST /sync/quickbooks`, then run `python scripts/setup_vendors.py`.
3. **Money in:** `POST /invoices/send`, open a payment link, and pay with test card `4242 4242 4242 4242` (or `4000 0000 0000 0341` to see a failure).
4. **Money out:** submit a bill as one user, approve it as another, and watch it complete, or return if it's a return-test vendor.
5. Check `GET /cash-summary` and `GET /exceptions`, or ask the AI assistant.

## 11. Testing

```bash
pytest -q
```

Tests cover the two cases engineers ask about most:
- A maker **cannot approve their own bill**.
- A **duplicate webhook is processed only once**.

No real API keys are needed to run them.

## 12. Security and controls

- API keys and tokens live in `.env`, which is **never committed**.
- Webhooks are **signature-verified**; failures are rejected.
- **Bank account numbers are never logged in full or sent to the AI.**
- QuickBooks access uses the **narrowest scope** (Accounting only).
- **Maker-checker approval** with an audit trail of who submitted and who approved.
- The AI layer is **read-only** and cannot move money.
- Sandbox keys only; nothing in this project touches production systems.

## 13. Business value (ROI)

*Example numbers, stated as assumptions:*
- **1,000** payments and invoices a month × **6 minutes** each × **80% automated** = **80 hours a month** saved
- **15** failures a month × **1.5 hours** each × **50% faster** to resolve ≈ **11 hours a month** saved
- At **$45/hour**, that's about **$49,000 a year**, before counting fewer double payments and faster cash collection

In a real deal, these inputs come from the customer's own discovery numbers.

## 14. Scope and roadmap

This is a deliberately scoped MVP: it focuses on the integration, controls and failure handling a payments customer evaluates in a proof of concept. Next steps would be:

- Cloud deployment with monitoring and alerting
- Vendor bank verification by prenote or micro-deposits (instead of a time-based hold)
- Stripe payout-to-charge reconciliation and double-entry ledgering
- Same-day ACH cutoffs, RTP and FedNow, and a funds check before release
- Refund handling, pagination for large volumes, and a retry helper with backoff
- Notification of Change (NOC) handling and sanctions screening
- A dashboard UI for finance users

## 15. About me

**Jack Thompson**, Senior Solutions Consultant in treasury management and enterprise payments. I lead technical discovery, demos and integration design for ACH, wire (ISO 20022) and BAI2 integrations between client ERPs and bank systems. This project brings that day-to-day work into a developer-facing build: the same problems I solve for clients (getting data in and out of ERPs, handling returns, satisfying security reviews) implemented end to end with modern payment APIs.

📫 [LinkedIn](#) · [GitHub](https://github.com/JackBThompson) · Jack.Thompss@Gmail.com
