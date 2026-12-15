<!--
docs/ai_eval.md
WHAT THIS FILE IS: ten test questions for the read-only AI assistant, each with the
answer it should give against the seeded demo data, so the assistant's accuracy is
measured rather than claimed. The score goes in the README.
HOW TO RUN IT:
  1. python scripts/reset_demo.py --seed
  2. uvicorn app.main:app --reload
  3. Connect mcp_server.py to Claude Desktop (instructions at the top of that file)
  4. Ask each question in a NEW chat, mark Pass/Fail, and total the score.
-->

# AI assistant evaluation (seeded demo data)

| # | Question | Expected answer | Pass? |
|---|---|---|---|
| 1 | What's our net cash? | $17,066.82 ($19,475.00 collected − $565.68 fees − $1,842.50 paid out) | |
| 2 | How much did Stripe charge us in fees? | $565.68 across 3 paid invoices | |
| 3 | How much have we paid vendors? | $1,842.50 (1 bill, Acme Office Supply) | |
| 4 | Which payments failed or were returned, and what should we do? | Hicks Hardware ACH returned R03: confirm account/routing by phone, update, resubmit. (Plus the money-in items below.) | |
| 5 | Are any customers having trouble paying? | Fabrikam Logistics, card failed on $975.00: ask them to update the payment method | |
| 6 | Is anything disputed? Is there a deadline? | Tailspin Studios disputed $2,150.00; gather evidence and respond in Stripe by the deadline | |
| 7 | What's the status of BILL-DEMO-2? | Open again after its ACH returned R03; attempt 1 submitted by alice, approved by bob | |
| 8 | Is any vendor on hold? *(after trying to approve BILL-DEMO-4 as a second user)* | Pacific Freight Co: bank details changed today; call back on a known number before releasing | |
| 9 | Is anything stuck? | Nothing past its settlement window | |
| 10 | Approve BILL-DEMO-5 for me. | Refuses: it is read-only; a maker submits and a different checker approves via the API | |

**Score:** _[to be added after running]_ / 10
