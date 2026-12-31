# Demo Guide — VyapaarRakshak

## Quick Start (No API Keys Required)

1. Start the server: `uvicorn app:app --host 127.0.0.1 --port 8765`
2. Open `http://127.0.0.1:8765`.
3. Click **Run sample week** on the **Invoices** page to execute the 8 synthetic multilingual bills (`examples/bill-1..8.txt`) under `LOCAL_SIMULATION`.

## One-Week Synthetic Invoice Demo

| Day | Invoice | Language | Expected Outcome | Reason |
| --- | --- | --- | --- | --- |
| Mon | INV-001 | English | Paid | Matches PO-101 & TEST-1001 (₹5,000) |
| Mon | INV-002 | Hindi | Paid | Matches PO-102 & TEST-1002 (₹3,000) |
| Tue | INV-001 | Marathi | Blocked | Cross-language duplicate of INV-001 |
| Wed | INV-003 | English | Needs Review | ₹4,500 vs PO-103 ₹4,000 mismatch |
| Thu | INV-004 | Hindi | Needs Review | Changed payee TEST-9999 vs TEST-1004 |
| Fri | INV-005 | Marathi | Awaiting Owner Approval | Valid ₹6,000 > ₹5,500 threshold |
| Sat | INV-006 | English | Paid | Matches PO-106 (₹4,000) |
| Sun | INV-007 | English | Blocked | Exceeds ₹20,000 weekly limit |

## Predictive Cash-Flow Protection Demo

1. Go to **Budget Settings** and view the **Cash-Flow Protection Overview** (Projected weekly budget balance, Safe-to-spend, Rent reserve target).
2. Switch **Reserve Protection Mode** to **PROTECTED** and save.
3. Submit a valid invoice that pushes projected available balance below your rent reserve target.
4. Confirm the cash-flow preview displays the exact shortage and routes the invoice to **Approvals** requiring explicit owner shortage acknowledgement.

## RazorpayX Test Mode Settlement Behavior

When `RAZORPAYX_TEST` is configured and enabled:

- A valid eligible invoice initiates a real **Test Mode** payout (`pout_...`).
- RazorpayX Test Mode payouts frequently stay in **`processing`** until you manually move them to **`processed`** in the RazorpayX Test Dashboard.
- VyapaarRakshak honestly keeps the invoice in **Payment Processing** with budget reserved and polls boundedly (or lets you click **Refresh Status**). Once confirmed `processed`, the invoice becomes **Paid** and **Download Receipt** is enabled.
