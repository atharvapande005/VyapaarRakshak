# Evaluation Methodology — VyapaarRakshak (RP-1)

## Datasets

Evaluation runs inside an isolated temporary SQLite database using the production `_create_and_decide_invoice()` engine with `LOCAL_SIMULATION` (zero operational DB mutation, zero external RazorpayX API calls):

- **`original_week` (8 cases):** The original sample-week synthetic bills (`EVAL-W1`..`EVAL-W8`).
- **`rp1_extended` (16 cases):** Extended RP-1 scenarios (`RP1-01`..`RP1-16`) covering genuine match, duplicate, amount mismatch, changed payee, unauthorized beneficiary, budget exceeded, above threshold, partial delivery, individual product price manipulation, unknown supplier, missing PO, Hindi invoice, Marathi invoice, cross-language match, incorrect invoice total, and cross-language duplicate.
- **`combined` (24 cases):** Both datasets executed under identical frozen rules (`₹20,000` weekly limit, `₹5,500` approval threshold, `₹3,000` advisory rent reserve).

## Verified Combined Benchmark Results (`RP1-v2.0`)

| Metric | AI Agent | Manual Baseline |
| --- | ---: | ---: |
| Total evaluated invoices | 24 | 24 |
| Invoice matching accuracy | 24/24 (100.0%) | N/A |
| Correct first-decision accuracy | 24/24 (100.0%) | 7/24 (29.2%) |
| Approval-rule compliance | 2/2 (100.0%) | 0/2 (0.0%) |
| Duplicate detection rate | 3/3 (100.0%) | 3/3 (100.0%) |
| Changed-payee detection rate | 2/2 (100.0%) | N/A |
| False positive rate | 0/7 (0.0%) | N/A |
| Unsafe attempts prevented | 15/15 (100.0%) | 7/15 (46.7%) |
| Potential unsafe invoice value prevented | ₹33,400.00 | N/A |
| Review time | Automated | 78 seconds |

## Blind Manual Baseline Protocol

When a reviewer clicks **Start Manual Review**, `GET /api/evaluation/manual-pack` returns only raw invoices, POs/GRNs, and frozen rules. Expected answers, AI decisions, scores, and hints are strictly stripped. Review duration is measured from modal open to submission.

## Disclosures & Limitations

- Results come from a **synthetic controlled benchmark**, not production invoices.
- Manual baseline reflects a **single human reviewer** on a small sample (24 cases).
- Benchmark payment execution uses a **mocked local ledger** (`LOCAL_SIMULATION`), not live RazorpayX calls.
- The benchmark does **not** measure Gemini multimodal OCR accuracy on scanned images.
- Potential unsafe value prevented (₹33,400) represents face value of blocked/held risky bills, not actual realized financial savings.
