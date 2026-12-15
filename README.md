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

*(Customer scenario is fictional, based on patterns I see onboarding treasury clients. The full write-up is in [`docs/discovery_brief.md`](docs/discovery_brief.md).)*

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
   - **`charge.refunded`** → records the refunded amount and adds an exception to adjust the books.
   - **`charge.dispute.created`** → adds an exception with the evidence deadline: *gather evidence and respond before it.*

### Money out (Modern Treasury)
1. Open bills and vendors are pulled from QuickBooks. Each vendor gets a bank account (counterparty) in Modern Treasury.
2. A **maker** submits a bill; a **different person** (the checker) approves it.
3. On approval, one payment order is created: **ACH by default, wire above $25,000.**
4. Modern Treasury sends webhooks as the payment moves. The service verifies the signature, skips duplicates, **fetches the payment's current status from the API**, then:
   - **Completed** → books the bill payment in QuickBooks; the bill is marked paid.
   - **Returned** (for example R03, *no account found*) → nothing is booked (or the booking is reversed), the bill reopens, and an exception is raised with the return code and next step.

### Reporting and AI
- **`/cash-summary`**: cash collected, Stripe fees, cash paid out, and net.
- **`/exceptions`**: every open failure from both sides, each with a next step and how many days it has been open.
- **`/reports/stuck`**: approved vendor payments not settled after 3 days, and invoices unpaid 30 days after sending.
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
| QuickBooks unavailable when a payment settles | Payment is kept, an exception is raised, and `POST /qbo/rebook` books it later |
| Processing crashes mid-webhook | The event ID is released and a 500 is returned, so the provider's retry is processed |

## 7. Tech stack

### Languages used

| Language | Where | Roughly how much |
|---|---|---|
| **Python 3.11+** | All application logic: the API, webhooks, provider integrations, scripts, MCP server, tests | ~90% of the code |
| **SQL** (SQLite dialect) | `sql/schema.sql` (tables, constraints, partial unique indexes) and `sql/reports.sql` (CTEs, joins, aggregation, `UNION ALL`) | ~10% of the code |
| **Markdown + Mermaid** | README and `docs/`, including the architecture and sequence diagrams | docs |
| **JSON / TOML / YAML** | Sandbox vendor data, `pyproject.toml`, GitHub Actions CI workflow | config |

### Technologies and libraries

| Area | Technology | Used for |
|---|---|---|
| API framework | **FastAPI** + **Uvicorn**, **Pydantic** | REST endpoints, request validation, auto-generated OpenAPI docs at `/docs` |
| Money in | **Stripe API** (test mode, `stripe` Python SDK), **Stripe CLI** | Customers, invoices, hosted payment pages, fees, refunds, disputes, webhook signatures |
| Money out | **Modern Treasury API** (sandbox, `modern-treasury` SDK) | Counterparties, external accounts, ACH and wire payment orders, returns |
| ERP | **QuickBooks Online API** (sandbox), **OAuth 2.0** via `intuit-oauth`, `python-quickbooks` | Sync of invoices/vendors/bills; booking Payments and BillPayments; voiding on return |
| Data | **SQLite** + **SQL** | Local system of record for payment state, webhook log and exceptions |
| AI | **Model Context Protocol (MCP)** Python SDK 2.x (`MCPServer`), **Claude Desktop**, **httpx** | Read-only assistant tools over the report endpoints |
| Security | **HMAC-SHA256** (`hmac`, constant-time compare), **python-dotenv** | Webhook verification; secrets kept out of code |
| Testing / CI | **pytest**, FastAPI `TestClient`, **GitHub Actions** | 12 automated tests on Python 3.11–3.13, no API keys needed |
| Local webhooks | **ngrok** (Modern Treasury), **Stripe CLI** (Stripe) | Deliver sandbox webhooks to a laptop |

Everything runs on free sandbox or test accounts. **No real money moves.**

## 8. Project structure

```
AR-AP-Payments-Automation/
├── app/
│   ├── __init__.py        # marks app/ as a package
│   ├── config.py          # settings loaded from .env (secrets masked in /health)
│   ├── db.py              # the only module that touches SQLite: helpers, duplicate-webhook check, exceptions
│   ├── qbo.py             # QuickBooks OAuth + token refresh, sync, booking and voiding payments
│   ├── stripe_in.py       # money in: invoices and Stripe webhooks
│   ├── mt_out.py          # money out: vendor accounts, maker-checker, payment orders, MT webhooks
│   └── main.py            # FastAPI endpoints and webhook routes
├── sql/
│   ├── schema.sql         # tables (all money in integer cents) and integrity constraints
│   └── reports.sql        # cash summary, open exceptions, stuck payments
├── scripts/
│   ├── setup_vendors.py   # gives each vendor a sandbox bank account
│   └── reset_demo.py      # wipes the database; --seed loads fictional demo data
├── tests/
│   └── test_core.py       # 12 tests: controls, webhooks, failure handling
├── data/
│   └── vendor_bank_accounts.json   # fake sandbox bank details, incl. return-test vendors
├── docs/
│   ├── discovery_brief.md # the customer problem, written like a real discovery call
│   ├── architecture.md    # detailed diagrams with failure paths in red
│   ├── demo_script.md     # 5-minute demo walkthrough
│   └── ai_eval.md         # 10 test questions for the AI assistant
├── .github/workflows/tests.yml     # CI: runs pytest on every push
├── mcp_server.py          # read-only AI assistant tools
├── requirements.txt
├── pyproject.toml
├── .gitignore             # keeps .env, tokens and the database out of git
└── .env.example           # template for API keys (never commit .env)
```

## 9. API endpoints

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/health` | Service status and which providers are configured (secrets masked) |
| GET | `/qbo/connect` | Connect the QuickBooks sandbox (OAuth) |
| GET | `/qbo/callback` | OAuth redirect target (Intuit calls this) |
| POST | `/sync/quickbooks` | Pull open invoices, vendors and bills |
| POST | `/qbo/rebook` | Book any payment that settled while QuickBooks was unavailable |
| POST | `/invoices/send` | Send open invoices through Stripe; returns payment links |
| GET | `/invoices` | List invoices and their status |
| GET | `/vendors` | List vendors, last 4 digits of bank account, and hold status |
| PUT | `/vendors/{id}/bank-account` | Set up a vendor's bank account (a change starts the fraud hold) |
| GET | `/bills` | List bills, optionally by status |
| POST | `/bills/{id}/submit` | Maker submits a bill (`X-User` header) |
| POST | `/bills/{id}/approve` | Checker approves; creates the ACH or wire payment |
| GET | `/payments/{bill_id}` | Payment attempts and exceptions for a bill |
| GET | `/cash-summary` | Collected, fees, refunds, paid out, in flight, net (optional `start`/`end`) |
| GET | `/exceptions` | Open failures on both sides, with next steps |
| POST | `/exceptions/{id}/resolve` | Mark an exception handled (`X-User` header) |
| GET | `/reports/stuck` | Payments and invoices that should have settled by now |
| POST | `/webhooks/stripe` | Stripe events (signature-verified) |
| POST | `/webhooks/mt` | Modern Treasury events (signature-verified) |

Errors use standard status codes: **400** bad Stripe signature, **401** bad Modern Treasury signature, **404** not found, **409** business-rule conflict (already approved, same maker and checker, vendor on hold, QuickBooks not connected), **502** a provider rejected the request, **503** a provider isn't configured in `.env`.

## 10. Running it locally

### Quick start: no accounts needed (5 minutes)
Explore the API, reports, controls and AI assistant on fictional seeded data:
```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python scripts/reset_demo.py --seed
uvicorn app.main:app --reload                          # then open http://localhost:8000/docs
```
Try `GET /cash-summary`, `GET /exceptions`, then submit `BILL-DEMO-4` as `alice` and approve it as `alice` (blocked: self-approval) and as `bob` (blocked: vendor on hold). Creating real payment orders needs the sandbox setup below.

### Prerequisites for the full flow (all free)
- Python 3.11+
- [Stripe](https://dashboard.stripe.com/register) account in test mode, plus the [Stripe CLI](https://docs.stripe.com/stripe-cli)
- [Modern Treasury](https://app.moderntreasury.com/sign_up) sandbox
- [Intuit Developer](https://developer.intuit.com) account with a QuickBooks Online sandbox company and an app using the Accounting scope (redirect URI `http://localhost:8000/qbo/callback`)
- [ngrok](https://ngrok.com) for Modern Treasury webhooks

### Setup
```bash
git clone <repo-url> && cd AR-AP-Payments-Automation
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # then fill in your sandbox keys
python scripts/reset_demo.py                             # start with an empty database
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
2. `POST /sync/quickbooks`, then run `python scripts/setup_vendors.py` (edit vendor names in `data/vendor_bank_accounts.json` to pick your return-test vendors).
3. **Money in:** `POST /invoices/send`, open a payment link, and pay with test card `4242 4242 4242 4242` (or `4000 0000 0000 0341` to see a failure, `4000 0000 0000 0259` for a dispute).
4. **Money out:** submit a bill as one user, approve it as another, and watch it complete, or return if it's a return-test vendor.
5. Check `GET /cash-summary` and `GET /exceptions`, or ask the AI assistant (setup at the top of `mcp_server.py`).

## 11. Testing

```bash
pytest -v
```

12 tests run in about a second, with **no API keys or internet**: they drive the real FastAPI app and SQLite rules, with small fakes standing in for Stripe, Modern Treasury and QuickBooks.

| Area | What's proven |
|---|---|
| Controls | A maker **cannot approve their own bill**; a bill **cannot be approved twice**; the **database itself refuses** a second live payment; a vendor with a recent bank change is **held**; ACH below $25,000 and wire above |
| Webhooks | A **duplicate webhook is processed only once** (Stripe and Modern Treasury); **forged webhooks are rejected**; a late, out-of-order event **can't move a completed payment backwards** |
| Failure handling | A **returned ACH (R03)** voids the QuickBooks booking, reopens the bill and raises an exception, and the corrected bill can be paid with a new idempotency key; a **failed card** lands in exceptions and the **cash summary adds up** |

The AI assistant is evaluated separately with 10 questions in [`docs/ai_eval.md`](docs/ai_eval.md). Score: *[to be added]*

## 12. Security and controls

- API keys and tokens live in `.env`, which is **never committed**.
- Webhooks are **signature-verified** (Stripe SDK; HMAC-SHA256 with a constant-time compare for Modern Treasury); failures are rejected.
- **Bank account numbers are never stored, logged in full or sent to the AI**: only the last 4 digits are kept locally; the full number goes only to Modern Treasury.
- QuickBooks access uses the **narrowest scope** (Accounting only), with a CSRF `state` check on the OAuth callback; tokens are stored in a git-ignored, owner-only file.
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
- Automatic QuickBooks adjustments for refunds, pagination for large volumes, and a queue with retry/backoff for webhook processing
- Real user authentication and role-based approval limits (the `X-User` header stands in for SSO)
- Notification of Change (NOC) handling and sanctions screening
- A dashboard UI for finance users

## 15. About me

*[to be added]*
