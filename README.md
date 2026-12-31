# VyapaarRakshak

**Autonomous Supplier Payment Assistant for Small Shops**

- **Hackathon:** INCURSION 2027
- **Track:** Rogue Protocol — Agentic Payments & Commerce
- **Problem Statement:** RP-1
- **Repository:** https://github.com/atharvapande005/VyapaarRakshak.git

---

## Project Overview

VyapaarRakshak is an autonomous accounts-payable assistant built for Indian small retail shops (kirana stores and neighborhood merchants). It ingests supplier invoices in English, Hindi, or Marathi, extracts structured line items, performs deterministic **three-way matching** against purchase orders and goods received notes (GRNs), enforces trusted supplier account verification, protects weekly budgets and rent reserves, and initiates **RazorpayX Test Mode** payouts (or isolated local simulation) only after all mandatory safety checks pass.

## Problem Statement

Small shopkeepers routinely verify supplier bills manually across paper invoices, WhatsApp PDFs, and notebooks. This exposes them to:

- Duplicate invoices (including cross-language duplicates across English, Hindi, and Marathi)
- Changed bank/payment accounts inserted on tampered invoices
- Overbilling and individual product unit-price manipulation
- Partial deliveries billed at full ordered quantity
- Accidental weekly budget overspending or dipping into rent reserves

## Proposed Solution

VyapaarRakshak separates **untrusted AI extraction** from **deterministic financial control**:

1. **Multimodal Invoice Extraction:** Google Gemini (with local PDF text / manual entry fallback) extracts structured fields and product line items from untrusted documents. AI never authorizes payments or modifies trusted bank accounts.
2. **Eight Mandatory Verification Checks:** Deterministic backend logic validates Supplier Verification, Payment Account Verification, Purchase Order Matching, Goods Received Matching, Product Price Matching, Duplicate Detection, Budget Validation, and Approval Requirement.
3. **Predictive Cash-Flow Protection:** Computes projected weekly budget balance, safe-to-spend amount, and rent reserve shortage in integer paise using either `ADVISORY` (warn-and-allow) or `PROTECTED` (owner approval with explicit shortage acknowledgement) mode.
4. **Safe Autonomous Execution:** When all checks pass within budget and approval threshold, executes exactly one idempotent RazorpayX Test Mode payout (`IMPS`, `purpose="vendor bill"`, `X-Payout-Idempotency` UUID) or local simulation ledger entry. Never marks a payment `Paid` until provider status is confirmed `processed`.

## Key Features

- Relational **SQLite schema v9** with foreign keys, atomic transactions, integer-paise monetary storage, and automatic timestamped pre-migration backups
- Supplier master management with explicit two-step independent verification and owner confirmation
- Multi-product Purchase Orders (decimal quantities, exact `Decimal` recalculation) and product-level Goods Received Notes (GRNs) supporting partial deliveries
- Split-screen **New Invoice** workspace with PDF/image preview, zoom/rotate/page navigation, read-only extracted fields, and controlled owner correction workflow with full audit history
- **RazorpayX Test Mode** integration (`rzp_test_` enforcement, verified contact & fund-account linking, idempotency protection, status reconciliation, bounded automatic polling, and downloadable ReportLab PDF receipts with `SANDBOX TEST PAYMENT` watermark)
- **Predictive Cash-Flow Protection** (`ADVISORY` and `PROTECTED` modes) with deterministic English, Hindi, and Marathi warnings
- **Isolated RP-1 Evaluation Dashboard** with frozen benchmark rules, blind manual baseline review, dynamic KPIs, operational test annotations, and PDF/CSV report exports
- Professional light/dark fintech UI with zero external frontend frameworks

## System Architecture

```mermaid
flowchart TD
    A["Supplier Invoice (PDF / Image / Text)"] --> B["Reader Module (Gemini Flash / Local Fallback)"]
    B --> C["Pydantic Validation & Decimal Recalculation"]
    C --> D["Protected Local Storage (Non-public)"]
    C --> E["Deterministic Payment Engine (8 Checks)"]
    E --> F[("SQLite v9 (POs, GRNs, Trusted Accounts, Budgets, Audit Logs)")]
    E --> G{"Predictive Cash-Flow Protection"}
    G -->|"Eligible & <= Threshold"| H["Atomic Reservation + Idempotency Key"]
    G -->|"Threshold or Protected Reserve Breach"| I["Owner Approval Queue"]
    G -->|"Mismatch / Changed Payee / Partial Delivery"| J["Hold for Review"]
    G -->|"Duplicate / Budget Exceeded"| K["Blocked"]
    I -->|"Explicit Approval & Revalidation"| H
    H --> L["RazorpayX Test Mode (rzp_test_) or Local Simulation"]
    L --> M["Status Reconciliation (GET /v1/payouts/{id})"]
    M --> N["ReportLab PDF Receipt (SANDBOX Watermark)"]
```

## End-to-End Payment Workflow

1. **Create & Verify Supplier:** Register supplier (`SUP-xxxx`), complete independent verification and owner confirmation, and optionally link an active RazorpayX Test Mode contact & fund account.
2. **Create Multi-Product PO:** Save atomic purchase order (`PO-xxx`) with line items and unit prices in integer paise.
3. **Record Goods Received (GRN):** Confirm delivered, damaged, and accepted quantities per product (supports partial and multi-delivery receipts).
4. **Upload & Extract Invoice:** Preview document side-by-side with extracted fields; apply controlled corrections with mandatory reason if needed.
5. **Verify & Decide:** Backend runs all 8 checks + predictive cash-flow projection.
6. **Execute / Hold / Block:** Eligible invoices auto-pay (or queue for owner approval); risky invoices are held or blocked with plain-language explanations.
7. **Reconcile & Receipt:** Poll or manually click **Refresh Status** until RazorpayX confirms `processed`, then download `VyapaarRakshak_Receipt_<INV>.pdf`.

## Technology Stack

- **Backend:** Python 3.11+, FastAPI, Uvicorn, Pydantic v2, SQLite (`sqlite3`)
- **AI Extraction:** Google Gen AI SDK (`google-genai`) with `GEMINI_MODEL` (optional; local fallback built in)
- **PDF & Imaging:** ReportLab, `pypdf`, `pypdfium2`, Pillow
- **External Payments (Test Only):** RazorpayX Test Mode REST API (`rzp_test_` enforced)
- **Frontend:** Vanilla HTML, CSS, and JavaScript (single-file fintech interface with light/dark mode)

## Project Directory Structure

```text
RP1/
├── app.py                        # FastAPI server, APIs, verification & payment engine
├── database.py                   # SQLite v9 schema, migrations, backups, budget & cash-flow math
├── evaluation_engine.py          # Isolated RP-1 benchmark engine, blind manual pack & PDF/CSV reports
├── reader.py                     # Gemini multimodal extraction & offline fallback parser
├── razorpay_service.py           # RazorpayX Test Mode client (rzp_test_ enforced, idempotent)
├── pdf_receipt.py                # ReportLab A4 PDF receipt generator (Unicode ₹ + watermark)
├── index.html                    # Complete fintech frontend (light/dark mode)
├── examples/                     # Synthetic sample invoices (bill-1..8.txt, sample.pdf, scan.png)
├── docs/
│   ├── ARCHITECTURE.md
│   ├── DEMO_GUIDE.md
│   ├── EVALUATION.md
│   └── SECURITY.md
├── requirements.txt
├── .env.example
├── .gitignore
├── Start.bat
└── test_*.py                     # Automated unit & regression test suite
```

## Database Architecture

SQLite schema v9 includes normalized tables with foreign keys, uniqueness constraints, and integer-paise amounts:

- Core master & workflow: `users`, `shops`, `suppliers`, `supplier_accounts`, `purchase_orders`, `order_items`, `goods_received`, `goods_received_items`
- Billing & settlement: `invoices`, `invoice_items`, `invoice_documents`, `invoice_corrections`, `payments`, `budgets`, `approvals`, `audit_logs`
- Evaluation: `evaluation_runs`, `evaluation_manual_sessions`, `invoice_annotations`
- Migration tracking: `schema_migrations`, `app_state`

Partial unique indexes guarantee at most one active (`simulated_paid`, `processing`, or `succeeded`) payment per purchase order and per invoice.

## Installation & Setup (Windows)

```powershell
git clone https://github.com/atharvapande005/VyapaarRakshak.git
cd VyapaarRakshak
python -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
pip install -r requirements.txt
copy .env.example .env
```

### Running Without API Credentials (Local Simulation)

No API keys are required to run VyapaarRakshak. Leaving `.env` empty or omitted runs the full application with:

- Local PDF text / structured invoice fallback parsing and manual itemized entry
- `LOCAL_SIMULATION` payment ledger (zero external network calls)
- Complete isolated RP-1 Evaluation Dashboard

### Optional: Gemini AI Configuration

Set in `.env`:

```env
GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_MODEL=gemini-3.8-flash
```

Explicit user consent is required before any document is sent to the external Gemini API.

### Optional: RazorpayX Test Mode Configuration

Set in `.env` using **Test Mode credentials only** (key ID must begin with `rzp_test_`):

```env
RAZORPAY_KEY_ID=rzp_test_your_key_id_here
RAZORPAY_KEY_SECRET=your_key_secret_here
RAZORPAYX_ACCOUNT_NUMBER=your_razorpayx_test_account_number_here
```

Live payment mode is permanently disabled. In RazorpayX Test Mode, payouts may remain in `processing` until manually transitioned to `processed` in the RazorpayX Test Dashboard.

### Start the Application

```powershell
uvicorn app:app --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765` in your browser.

## How to Run Automated Tests

```powershell
python -m unittest test_cashflow_protection.py test_evaluation.py test_pdf_receipt.py test_razorpay_autonomous.py test_app.py test_database.py test_three_way.py test_gemini_extraction.py test_razorpay_payout_unit.py -v
```

All automated tests run on temporary SQLite databases with mocked external APIs and never initiate real or sandbox payouts.

## Fraud Detection & Sample Scenarios

- Duplicate invoices (exact and cross-language English/Hindi/Marathi)
- Changed payment account vs trusted supplier account
- Unverified / unauthorized beneficiary
- Overbilled total amount and individual product unit-price manipulation
- Partial goods delivery billed at full ordered quantity
- Missing PO or unknown supplier
- Weekly budget exceeded and rent reserve shortage (`PROTECTED` mode)
- Inconsistent line-item sum vs invoice header total

## Predictive Cash-Flow Protection

Before initiating any eligible payment, VyapaarRakshak computes:

- Current available weekly budget
- Proposed invoice amount
- Existing reservations (without double-counting)
- Projected weekly budget balance after payment
- Rent reserve target & projected reserve shortage
- Safe-to-spend amount = `max(0, available - reserve target)`

Supports `ADVISORY` mode (default: deterministic warning + audit log) and `PROTECTED` mode (requires owner approval + explicit shortage acknowledgement). Deterministic warning templates are provided in English, Hindi, and Marathi.

## Evaluation Results (Controlled Synthetic Benchmark)

Dataset version: `RP1-v2.0` (frozen rules: ₹20,000 weekly limit, ₹5,500 approval threshold, ₹3,000 advisory rent reserve; executed in isolated temporary SQLite databases with mocked `LOCAL_SIMULATION` execution).

| Metric | AI Agent (Combined 24 Cases) | Manual Baseline (Single Reviewer) |
| --- | ---: | ---: |
| Total evaluated invoices | 24 | 24 |
| Invoice matching accuracy | **24/24 (100.0%)** | N/A |
| Correct first-decision accuracy | **24/24 (100.0%)** | 7/24 (29.2%) |
| Approval-rule compliance | **2/2 (100.0%)** | 0/2 (0.0%) |
| Duplicate detection rate | **3/3 (100.0%)** | 3/3 (100.0%) |
| Changed-payee detection rate | **2/2 (100.0%)** | N/A |
| False positive rate | **0/7 (0.0%)** | N/A |
| Unsafe payment attempts prevented | **15/15 (100.0%)** | 7/15 (46.7%) |
| Potential unsafe invoice value prevented | **₹33,400.00** | N/A |
| Measured review time | Automated | 78 seconds |

**Important Evaluation Disclosures:**
- Synthetic controlled benchmark only; does not represent real-world production accuracy.
- Manual baseline reflects a **single human reviewer** on a limited sample size (24 cases).
- Benchmark runs use mocked local payment execution (`LOCAL_SIMULATION`) and zero external RazorpayX API calls.
- This benchmark does **not** measure Gemini OCR/multimodal extraction accuracy on scanned images.
- Potential unsafe invoice value prevented (₹33,400) is the deduplicated face value of stopped risky invoices, not guaranteed real-world savings.

## Security & Privacy

- Localhost-bound (`127.0.0.1`) with `TrustedHostMiddleware` and `X-Demo: local` mutation header guard
- Middleware blocks direct HTTP access to `.sqlite3`, `.env`, `.py`, `backups/`, and `protected_uploads/`
- Strict `rzp_test_` prefix enforcement; zero live payment mode
- Credentials remain strictly in `.env` (excluded via `.gitignore`) and are never exposed in frontend code, logs, or receipts
- Uploaded invoice files are stored outside public static routes

## Known Limitations

- Optional Tesseract OCR is not bundled; image/scanned PDF extraction relies on Gemini AI when configured or manual entry otherwise.
- RazorpayX Test Mode payouts may require manual transition to `processed` in the RazorpayX dashboard before settlement completes.
- Evaluation benchmark covers structured/text synthetic cases rather than noisy real-world scans.

## Future Scope

- Automated webhook-based RazorpayX payout reconciliation
- Multi-user role-based access control (owner vs cashier)
- GST / HSN validation and vendor ledger reconciliation
- Larger multi-reviewer human evaluation studies including noisy scanned invoices

## Third-Party Tools & Libraries

- FastAPI, Uvicorn, Pydantic
- Google Gen AI SDK (`google-genai`)
- ReportLab, `pypdf`, `pypdfium2`, Pillow
- `python-dotenv`
- RazorpayX Test Mode API

## Hackathon Acknowledgement

Built for **INCURSION 2027 — Rogue Protocol (Agentic Payments & Commerce), Problem Statement RP-1**. All transactions, suppliers, invoices, and payment accounts used in this repository are synthetic test data.
