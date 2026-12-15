<!--
docs/discovery_brief.md
WHAT THIS FILE IS: the customer problem, written the way it would come out of a real
discovery call, BEFORE any technology is mentioned. Solutions work starts here.
The customer is fictional: a composite of patterns seen onboarding treasury clients.
No real client names or data are used.
HOW TO USE IT: open the demo with this page (0:00-0:40 in docs/demo_script.md).
-->

# Discovery brief: Meridian Components (fictional)

**Company:** 300-person B2B manufacturer of industrial components
**Systems today:** QuickBooks Online (system of record), one commercial bank portal, spreadsheets
**People in the call:** Controller (economic buyer), AR lead, AP lead, IT manager (security reviewer)

## Volumes

| Measure | Monthly | Notes |
|---|---|---|
| Customer invoices sent | ~400 | Average $4,800, net-30 terms |
| Vendor bills paid | ~600 | 90% ACH, ~10/month wires over $25k |
| Payment failures (declines, disputes, ACH returns) | ~15 | Mostly R01/R03 returns and card declines |
| People touching payments | 4 FTE | 2 AR, 2 AP |

## How it works today

**Money in.** The AR team emails PDF invoices from QuickBooks. Each morning someone logs into the bank portal, exports yesterday's deposits to a spreadsheet, matches them to open invoices by amount and customer name, then records each payment in QuickBooks by hand.

**Money out.** The AP lead keys every vendor payment into the bank portal from the QuickBooks bill. A second person approves in the portal, but the bank portal has no link back to the bill, so nothing stops the same bill being keyed twice. After the payment goes out, AP marks the bill paid in QuickBooks.

**Failures.** A returned ACH shows up on the bank's return report one to three days later. Nobody owns watching that report, so returns are often noticed when the vendor calls asking where their money is. Card declines and disputes arrive by email to whoever set up the processor account.

## Pain points (in their words)

1. *"Month-end close takes three extra days because half of it is matching deposits."*
2. *"Last quarter we paid the same $18,000 invoice twice. We got it back, but it took six weeks."*
3. *"We had a vendor 'change their bank details' by email. It was a scam. We caught it by luck."*
4. *"When the CFO asks what cash came in and what went out this week, it takes me half a day."*
5. *"We find out about a return when the vendor calls us angry."*

## What success looks like

| Success criterion | How we'd measure it |
|---|---|
| Payments booked in QuickBooks without manual entry | ≥ 80% of invoices and bills |
| Every failure visible the same day, with an owner and next step | 100% of declines, disputes and returns |
| Zero double payments | Enforced by system controls, not by people remembering |
| Bank-detail changes can't be paid without a check | Payment hold + call-back procedure |
| "What came in / went out / is stuck" answered in seconds | One report, or ask the assistant |

## Constraints and requirements

- QuickBooks stays the system of record. No new ERP.
- Every payment needs two people (maker and checker). Auditors require it.
- IT requires: no stored bank account numbers outside the payment provider, signed webhooks, least-privilege API scopes, keys out of source code.
- Finance wants AI help with answers, but **no AI may move money**.

## Proposed next step

A proof of concept on sandbox accounts covering one full cycle in each direction, the controls above, and the failure paths. See [`architecture.md`](architecture.md).
