# Budgeting and interpreting results

## Budget workflow

| MCP tool | Outcome |
|---|---|
| refresh_household / refresh_status | Collect a complete household window; confirm the dates and accounts before reporting |
| list_accounts | Discovered account types, coverage, current/available balances |
| transactions | Paginated transaction evidence for cash, savings, loan and credit-card accounts |
| spending_habits | Identified merchant spending, categories, refunds, purchase frequency and monthly trends |
| cash_budget | Monthly inflows/outflows, category totals, net cash and a change-of-circumstances scenario |
| review_automatic_payments | BNZ upcoming payments per account (date, payee, amount, frequency), posted APs, regular debits and recurring spending candidates |

For an income change, use all checking/savings accounts, compare the last year with recent months, set replacement_monthly_net_income to expected combined take-home pay (including zero), and adjust monthly expenses for known changes. Use exclude_one_off_ids for exceptional transactions in the scenario. Keep final pay/redemption proceeds distinct from sustainable income. Loan and credit-card repayments leaving cash accounts count in the cash budget. Drill into the other accounts to understand them; adding card purchases again double-counts them. The service excludes identified transfers between selected accounts. Missing identifiers, refunds, financing receipts and unmatched transfers need review. Monthly net is a historical average and does not prove the household has cash on each bill's due date.

Look for new, changed, disappearing, suspended and internal APs by comparing upcoming rows with posted history. A recurring card payment or direct debit can be a commitment even though BNZ omits it from Upcoming. A future-dated one-off may appear there. Cadence and typical amounts are historical estimates. Compare to new income and expenses, add only the change from baseline, and identify unknown annual bills, obligations outside BNZ, and missing account coverage before declaring a surplus realistic.

BNZ references: https://www.bnz.co.nz/support/security/authentication/understanding-two-step-authentication
https://www.bnz.co.nz/support/internet-banking/essentials/viewing-users-and-permissions
https://www.bnz.co.nz/support/internet-banking/transactions-and-transfers/exporting-transactions
https://www.bnz.co.nz/support/internet-banking/payments/viewing-upcoming-payments

### Spending analysis

Use `spending_habits` with all relevant cash and card accounts and a common covered date range. This report is distinct from cash flow: it excludes card repayments, loans, identified internal transfers and ambiguous cash movements. Review unresolved transaction IDs separately. Merchant rules run locally, respect configured category overrides, and are approximate (especially mixed retailers). Refunds offset merchant totals but are not matched to individual purchases. This is not a reconciled household expenditure total. Existing `cash_budget` retains its cash-flow semantics.
