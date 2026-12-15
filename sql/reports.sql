-- =============================================================================
-- sql/reports.sql
-- -----------------------------------------------------------------------------
-- WHAT THIS FILE IS
--   The reconciliation and visibility layer. Three named queries answer the
--   question finance actually asks: "What came in, what went out, and what's
--   stuck?" They power GET /cash-summary, GET /exceptions, GET /reports/stuck
--   and the read-only AI assistant.
--
-- HOW NAMED QUERIES WORK
--   Each query starts with a line "-- name: <query_name>". app/db.py -> report()
--   splits this file on those markers and runs the one you ask for, with named
--   parameters (:start, :end, :stuck_days) bound safely by SQLite (never string
--   formatting, so there is no SQL injection).
--
-- HOW TO TEST IT YOURSELF
--   1. python scripts/reset_demo.py --seed         # fake data, no API keys needed
--   2. uvicorn app.main:app --reload
--   3. curl localhost:8000/cash-summary            # runs cash_summary
--      curl localhost:8000/exceptions              # runs open_exceptions
--      curl localhost:8000/reports/stuck           # runs stuck_payments
-- =============================================================================


-- name: cash_summary
-- -----------------------------------------------------------------------------
-- Cash in, cash out and net for a date window (defaults to all time).
--   collected  = invoices paid through Stripe (gross)
--   fees       = Stripe processing fees on those payments
--   refunded   = money given back to customers
--   paid_out   = vendor payments that COMPLETED (sent-but-unsettled is excluded,
--                because an ACH can still be returned; it shows as in_flight)
--   net        = collected - fees - refunded - paid_out
-- Values are returned in cents; the API layer adds dollar formatting.
-- -----------------------------------------------------------------------------
WITH money_in AS (
    SELECT COALESCE(SUM(amount_cents), 0)   AS collected_cents,
           COALESCE(SUM(fee_cents), 0)      AS fees_cents,
           COALESCE(SUM(refunded_cents), 0) AS refunded_cents,
           COUNT(*)                         AS invoices_paid
    FROM invoices
    WHERE status IN ('paid', 'refunded')
      AND paid_at >= :start AND paid_at < :end
),
money_out AS (
    SELECT COALESCE(SUM(amount_cents), 0) AS paid_out_cents,
           COUNT(*)                       AS bills_paid
    FROM payments
    WHERE status = 'completed'
      AND completed_at >= :start AND completed_at < :end
),
in_flight AS (
    SELECT COALESCE(SUM(amount_cents), 0) AS in_flight_cents,
           COUNT(*)                       AS payments_in_flight
    FROM payments
    WHERE status NOT IN ('completed', 'returned', 'failed', 'cancelled',
                         'denied', 'reversed', 'stopped')
)
SELECT money_in.collected_cents,
       money_in.fees_cents,
       money_in.refunded_cents,
       money_in.invoices_paid,
       money_out.paid_out_cents,
       money_out.bills_paid,
       in_flight.in_flight_cents,
       in_flight.payments_in_flight,
       money_in.collected_cents - money_in.fees_cents
         - money_in.refunded_cents - money_out.paid_out_cents AS net_cents
FROM money_in, money_out, in_flight;


-- name: open_exceptions
-- -----------------------------------------------------------------------------
-- Every open failure from BOTH sides in one list, newest first, each with its
-- plain-English next step and how many days it has been open (aging matters:
-- a dispute has a hard evidence deadline, an R02 blocks a vendor relationship).
-- -----------------------------------------------------------------------------
SELECT id,
       side,
       CASE side WHEN 'in' THEN 'money in (Stripe)' ELSE 'money out (Modern Treasury)' END
         AS side_label,
       ref_id,
       code,
       reason,
       next_step,
       amount_cents,
       created_at,
       CAST(julianday('now') - julianday(created_at) AS INTEGER) AS days_open
FROM exceptions
WHERE status = 'open'
ORDER BY created_at DESC, id DESC;


-- name: stuck_payments
-- -----------------------------------------------------------------------------
-- Anything that SHOULD have settled by now but hasn't:
--   * vendor payments approved more than :stuck_days ago that are still not
--     completed or returned (ACH normally settles in 1-2 business days)
--   * customer invoices sent through Stripe more than 30 days ago, still unpaid
-- -----------------------------------------------------------------------------
SELECT 'out'                 AS side,
       b.id                  AS ref_id,
       v.name                AS counterparty,
       p.rail                AS rail,
       p.status              AS status,
       p.amount_cents        AS amount_cents,
       b.approved_at         AS since,
       CAST(julianday('now') - julianday(b.approved_at) AS INTEGER) AS days_waiting
FROM bills b
JOIN payments p ON p.bill_id = b.id
JOIN vendors  v ON v.id = b.vendor_id
WHERE p.status NOT IN ('completed', 'returned', 'failed', 'cancelled',
                       'denied', 'reversed', 'stopped')
  AND b.approved_at < datetime('now', '-' || :stuck_days || ' days')

UNION ALL

SELECT 'in'                  AS side,
       i.id                  AS ref_id,
       i.customer_name       AS counterparty,
       'stripe_invoice'      AS rail,
       i.status              AS status,
       i.amount_cents        AS amount_cents,
       i.updated_at          AS since,
       CAST(julianday('now') - julianday(i.updated_at) AS INTEGER) AS days_waiting
FROM invoices i
WHERE i.status = 'sent'
  AND i.updated_at < datetime('now', '-30 days')

ORDER BY days_waiting DESC;
