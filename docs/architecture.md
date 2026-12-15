<!--
docs/architecture.md
WHAT THIS FILE IS: the detailed system diagram, so a reviewer sees the whole design at a
glance: money in on the left, money out on the right, QuickBooks on top, reports and the
AI layer underneath. Failure paths (failed card, dispute, ACH return, held vendor) are RED.
HOW TO VIEW IT: GitHub renders the Mermaid blocks automatically. Locally, paste a block
into https://mermaid.live or use a Markdown preview with Mermaid support.
-->

# Architecture

## System overview

```mermaid
flowchart TB
    QBO[("QuickBooks Online<br/>system of record<br/>invoices · vendors · bills")]

    subgraph IN ["MONEY IN (accounts receivable)"]
        direction TB
        Cust([Customer]) -->|pays hosted invoice| Stripe[Stripe<br/>test mode]
        CardFail["❌ Card declined<br/>invoice.payment_failed"]
        Dispute["❌ Dispute<br/>charge.dispute.created"]
        Stripe -.-> CardFail
        Stripe -.-> Dispute
    end

    subgraph CORE ["FastAPI service (this repo)"]
        direction TB
        API["REST API + webhook receivers<br/>signature check → duplicate check → act"]
        Controls{"Controls<br/>maker ≠ checker<br/>bank-change hold<br/>one live payment per bill"}
        DB[("SQLite<br/>integer cents<br/>webhook_log · exceptions")]
        API --> Controls
        API --> DB
    end

    subgraph OUT ["MONEY OUT (accounts payable)"]
        direction TB
        Maker([Maker]) -->|submit| API
        Checker([Checker]) -->|approve| API
        MT[Modern Treasury<br/>sandbox] -->|ACH ≤ $25k · wire above| Vendor([Vendor])
        Return["❌ ACH return<br/>R02 / R03"]
        Hold["❌ Vendor on hold<br/>bank details changed"]
        MT -.-> Return
        Controls -.-> Hold
    end

    QBO -->|sync open items| API
    API -->|create + send invoices| Stripe
    Stripe -->|webhooks: paid · failed · refunded · disputed| API
    Controls -->|payment order + idempotency key| MT
    MT -->|webhooks: completed · returned| API
    API -->|book Payment / BillPayment<br/>void on return| QBO

    DB --> Reports["Reports (SQL)<br/>cash summary · exceptions · stuck"]
    CardFail --> Reports
    Dispute --> Reports
    Return --> Reports
    Hold --> Reports
    Reports --> AI["Read-only AI assistant<br/>MCP server → Claude"]

    classDef fail fill:#fde2e2,stroke:#c62828,color:#7f1d1d,stroke-width:2px;
    classDef store fill:#eef2ff,stroke:#3949ab;
    classDef ai fill:#ecfdf5,stroke:#047857;
    class CardFail,Dispute,Return,Hold fail;
    class QBO,DB store;
    class AI ai;
```

## Money out, step by step (including the failure path)

```mermaid
sequenceDiagram
    autonumber
    actor Maker
    actor Checker
    participant API as FastAPI
    participant DB as SQLite
    participant MT as Modern Treasury
    participant QBO as QuickBooks

    Maker->>API: POST /bills/{id}/submit (X-User: alice)
    API->>DB: open → submitted (compare-and-set)
    Checker->>API: POST /bills/{id}/approve (X-User: bob)
    API->>API: checker ≠ maker? vendor not on hold?
    API->>DB: submitted → approved, reserve payment row (unique index)
    API->>MT: create payment order (idempotency_key = bill-{id}-attempt-N)
    MT-->>API: webhook (HMAC-signed)
    API->>DB: claim event ID (skip if duplicate)
    API->>MT: GET payment order (current status = source of truth)
    alt completed
        API->>QBO: create BillPayment
        API->>DB: bill → paid
    else returned (R02/R03)
        API->>QBO: void BillPayment (if already booked)
        API->>DB: bill → open, approvals cleared
        API->>DB: exception with code + next step
    end
```

## Where each guarantee lives

| Guarantee | Enforced in | How |
|---|---|---|
| Money never rounds | `sql/schema.sql`, everywhere | INTEGER cents; `Decimal` at the QuickBooks boundary |
| No double payment | `mt_out.approve_bill`, `schema.sql` | compare-and-set status, partial unique index, idempotency key |
| Maker ≠ checker | `mt_out.approve_bill`, `schema.sql` | Python check + `CHECK (approved_by <> submitted_by)` |
| Fraud hold | `db.vendor_on_hold` | blocks payment for `VENDOR_HOLD_DAYS` after a bank change |
| Authentic webhooks | `main.py`, `stripe_in`, `mt_out` | Stripe SDK signature check; HMAC-SHA256 with constant-time compare |
| Exactly-once events | `db.claim_webhook` | primary key on (source, event_id); released on crash so retries work |
| Out-of-order safety | `mt_out.handle_event`, `db.mark_invoice_paid` | re-fetch current state; compare-and-set "paid" |
| Book only settled money | `mt_out.apply_status` | QuickBooks booking on `completed`, voided on later return |
| AI can't move money | `mcp_server.py` | GET-only tools, `read_only_hint`, no full account numbers in the API |
