-- =============================================================================
-- sql/schema.sql
-- -----------------------------------------------------------------------------
-- WHAT THIS FILE IS
--   The single source of truth for where all project data lives. It defines six
--   tables: invoices (money in), vendors and bills and payments (money out),
--   webhook_log (exactly-once event processing) and exceptions (one list of
--   everything that went wrong, on both sides).
--
-- DESIGN RULES ENFORCED HERE (not just in Python)
--   * All money is stored as INTEGER cents (12500 = $125.00). Floating point is
--     never used for money because it rounds; Stripe and Modern Treasury both
--     use integer minor units, so cents flow through untouched.
--   * Status columns use CHECK constraints so a typo can never write a bad state.
--   * "One live payment per bill" is a partial UNIQUE index on payments, so even
--     a bug in the Python code cannot create two active payments for one bill.
--   * Full bank account numbers are never stored, only the last four digits.
--
-- HOW IT IS USED
--   app/db.py -> init_db() runs this whole file once at startup. Every statement
--   uses IF NOT EXISTS, so running it again is harmless.
--
-- HOW TO TEST IT YOURSELF
--   sqlite3 /tmp/check.db < sql/schema.sql      # creates the tables, no errors
--   sqlite3 /tmp/check.db ".tables"             # lists the six tables
--   sqlite3 /tmp/check.db ".schema payments"    # shows the partial unique index
-- =============================================================================

PRAGMA foreign_keys = ON;

-- -----------------------------------------------------------------------------
-- INVOICES (accounts receivable / money in)
-- One row per QuickBooks invoice that is open or has been sent through Stripe.
-- id is our own readable key: "INV-<QuickBooks Id>".
-- Lifecycle: open -> sent -> paid (or refunded). A failed card leaves the
-- invoice "sent" (still collectible) and raises an exception instead.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS invoices (
    id                        TEXT PRIMARY KEY,
    qbo_id                    TEXT NOT NULL UNIQUE,
    qbo_customer_id           TEXT NOT NULL,
    customer_name             TEXT NOT NULL,
    customer_email            TEXT,
    doc_number                TEXT,
    amount_cents              INTEGER NOT NULL CHECK (amount_cents >= 0),
    status                    TEXT NOT NULL DEFAULT 'open'
                              CHECK (status IN ('open', 'sent', 'paid', 'refunded')),
    stripe_customer_id        TEXT,
    stripe_invoice_id         TEXT UNIQUE,
    stripe_payment_intent_id  TEXT,
    stripe_charge_id          TEXT,
    hosted_invoice_url        TEXT,
    fee_cents                 INTEGER NOT NULL DEFAULT 0 CHECK (fee_cents >= 0),
    refunded_cents            INTEGER NOT NULL DEFAULT 0 CHECK (refunded_cents >= 0),
    paid_at                   TEXT,
    qbo_payment_id            TEXT,           -- set once booked in QuickBooks
    created_at                TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at                TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_invoices_status ON invoices(status);
CREATE INDEX IF NOT EXISTS idx_invoices_charge ON invoices(stripe_charge_id);
CREATE INDEX IF NOT EXISTS idx_invoices_pi     ON invoices(stripe_payment_intent_id);

-- -----------------------------------------------------------------------------
-- VENDORS (who we pay)
-- QuickBooks has no bank details, so the Modern Treasury counterparty and
-- external account IDs live here. bank_changed_at is set only when an EXISTING
-- bank account is replaced; that timestamp drives the fraud hold.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS vendors (
    id                  TEXT PRIMARY KEY,         -- "VEN-<QuickBooks Id>"
    qbo_id              TEXT NOT NULL UNIQUE,
    name                TEXT NOT NULL,
    email               TEXT,
    mt_counterparty_id  TEXT,
    mt_account_id       TEXT,                     -- MT external account we pay into
    account_last4       TEXT,                     -- never the full number
    bank_changed_at     TEXT,                     -- NULL = never changed
    created_at          TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

-- -----------------------------------------------------------------------------
-- BILLS (accounts payable / money out)
-- Lifecycle: open -> submitted (maker) -> approved (checker, payment created)
--            -> paid (payment completed and booked)
-- A returned or failed payment sends the bill back to "open" so it can be
-- corrected and re-submitted through the full maker-checker flow again.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bills (
    id            TEXT PRIMARY KEY,               -- "BILL-<QuickBooks Id>"
    qbo_id        TEXT NOT NULL UNIQUE,
    vendor_id     TEXT NOT NULL REFERENCES vendors(id),
    doc_number    TEXT,
    amount_cents  INTEGER NOT NULL CHECK (amount_cents > 0),
    due_date      TEXT,
    status        TEXT NOT NULL DEFAULT 'open'
                  CHECK (status IN ('open', 'submitted', 'approved', 'paid')),
    submitted_by  TEXT,
    submitted_at  TEXT,
    approved_by   TEXT,
    approved_at   TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    -- A bill can never be approved by the same person who submitted it.
    CHECK (approved_by IS NULL OR approved_by <> submitted_by)
);

CREATE INDEX IF NOT EXISTS idx_bills_status ON bills(status);

-- -----------------------------------------------------------------------------
-- PAYMENTS (one row per payment ATTEMPT for a bill)
-- A bill may have several attempts over time (e.g. first ACH returned R03,
-- vendor fixes details, second attempt completes). Each attempt stores who
-- submitted and approved it, so the audit trail survives a reopen.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS payments (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_id               TEXT NOT NULL REFERENCES bills(id),
    attempt               INTEGER NOT NULL DEFAULT 1,
    mt_payment_order_id   TEXT UNIQUE,
    idempotency_key       TEXT NOT NULL UNIQUE,
    rail                  TEXT NOT NULL CHECK (rail IN ('ach', 'wire')),
    amount_cents          INTEGER NOT NULL CHECK (amount_cents > 0),
    status                TEXT NOT NULL,          -- mirrors Modern Treasury status
    return_code           TEXT,                   -- e.g. R02, R03
    return_reason         TEXT,
    submitted_by          TEXT NOT NULL,
    approved_by           TEXT NOT NULL,
    qbo_bill_payment_id   TEXT,                   -- set once booked in QuickBooks
    completed_at          TEXT,
    created_at            TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at            TEXT NOT NULL DEFAULT (datetime('now'))
);

-- The backstop for "never pay a bill twice": at most ONE payment per bill may be
-- in a live (non-terminal-failure) state. Returned/failed/cancelled attempts are
-- excluded so a corrected bill can be paid again.
CREATE UNIQUE INDEX IF NOT EXISTS one_live_payment_per_bill
    ON payments(bill_id)
    WHERE status NOT IN ('returned', 'failed', 'cancelled', 'denied', 'reversed', 'stopped');

-- -----------------------------------------------------------------------------
-- WEBHOOK_LOG (exactly-once processing)
-- Providers retry deliveries, so duplicates are expected. Every event ID is
-- claimed here BEFORE it is processed; the primary key makes a second claim fail.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS webhook_log (
    source       TEXT NOT NULL CHECK (source IN ('stripe', 'mt')),
    event_id     TEXT NOT NULL,
    event_type   TEXT,
    received_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (source, event_id)
);

-- -----------------------------------------------------------------------------
-- EXCEPTIONS (one list of everything stuck, from both sides)
-- side = 'in' (Stripe / customers) or 'out' (Modern Treasury / vendors).
-- Every row carries a plain-English next step so a finance user knows what to do.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS exceptions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    side          TEXT NOT NULL CHECK (side IN ('in', 'out')),
    ref_id        TEXT NOT NULL,                  -- INV-..., BILL-..., or provider ID
    code          TEXT NOT NULL,                  -- e.g. R03, card_failed, dispute
    reason        TEXT NOT NULL,
    next_step     TEXT NOT NULL,
    amount_cents  INTEGER,
    status        TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
    resolved_by   TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    resolved_at   TEXT
);

-- Never raise the same open problem twice (e.g. a vendor hold hit on every retry).
CREATE UNIQUE INDEX IF NOT EXISTS one_open_exception_per_problem
    ON exceptions(side, ref_id, code)
    WHERE status = 'open';
