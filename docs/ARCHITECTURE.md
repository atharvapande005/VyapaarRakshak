# Architecture — VyapaarRakshak

## Design Principles

1. **Untrusted AI, Deterministic Control:** Gemini extracts structured invoice data only. It never chooses payout destinations, overwrites trusted supplier accounts, or initiates payments.
2. **Integer-Paise Arithmetic:** All monetary values are stored and calculated in integer paise (`1 INR = 100 paise`) with `Decimal` parsing to eliminate floating-point drift.
3. **Atomic Budget & Duplicate Guards:** Partial unique indexes in SQLite prevent more than one active (`simulated_paid`, `processing`, or `succeeded`) payment per purchase order or invoice.
4. **Provider Consolidation:** Only `LOCAL_SIMULATION` and `RAZORPAYX_TEST` (`rzp_test_` enforced) are supported. Live banking mode is disabled.

## Eight Mandatory Verification Checks

Every invoice runs through `_decide_invoice()` in `app.py`:

1. **Supplier Verification** — Confirms active supplier exists in trusted master records.
2. **Payment Account Verification** — Matches claimed invoice account against trusted account; for `RAZORPAYX_TEST`, also requires verified & owner-confirmed contact + fund account mapping.
3. **Purchase Order Matching** — Links invoice to an exact active PO for the matched supplier.
4. **Goods Received Matching** — Verifies cumulative accepted quantities in `goods_received_items` cover billed quantities.
5. **Product Price Matching** — Compares per-product unit prices, line totals, and grand total against PO values.
6. **Duplicate Detection** — Blocks duplicate supplier invoice numbers (canonicalized across English/Hindi/Marathi) and POs already paid or processing.
7. **Budget Validation** — Ensures proposed amount fits within `limit - paid - reserved` using `database.compute_budget_summary()`.
8. **Approval Requirement** — Enforces owner approval threshold and (in `PROTECTED` mode) rent reserve protection before reserving funds once.

## Payment Lifecycle

- **Created / Extracted** → **Review** (hold or owner approval) or **Blocked** (duplicate / budget exceeded)
- **Eligible** → Atomic reservation (`payments.status='processing'`, `X-Payout-Idempotency` UUID persisted before HTTP call)
- **External Call (outside DB write lock)** → `POST /v1/payouts` (`mode="IMPS"`, `purpose="vendor bill"`, `queue_if_low_balance=false`)
- **Reconciliation** → `GET /v1/payouts/{payout_id}` (manual **Refresh Status** or bounded auto-polling). Only provider-confirmed `processed` transitions the payment to `succeeded` and the invoice to `Paid`.
- **Receipt Generation** → ReportLab A4 PDF (`pdf_receipt.py`) with embedded Unicode font (`₹`), IST timestamp, persisted verification checks, and subtle `SANDBOX TEST PAYMENT` watermark.
