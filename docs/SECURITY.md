# Security Model — VyapaarRakshak

## Credential Protection

- All API keys (`GEMINI_API_KEY`, `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, `RAZORPAYX_ACCOUNT_NUMBER`) are loaded exclusively from local `.env` on the backend.
- `.env`, databases (`*.sqlite3*`), backups (`backups/`), and uploaded documents (`protected_uploads/`) are excluded via `.gitignore`.
- No secrets are rendered in frontend HTML/JS, API responses, PDF receipts, or logs.

## Test Mode Only Enforcement

- `razorpay_service.py` strictly rejects any `RAZORPAY_KEY_ID` that does not start with `rzp_test_`.
- HTTP redirects are disabled on outbound payment requests.
- Live payment mode does not exist in the codebase or UI.

## Local Application Guards

- Server binds to `127.0.0.1` with `TrustedHostMiddleware` (`127.0.0.1`, `localhost`, `testserver`).
- Middleware returns `404` for any direct request matching `.sqlite3`, `.sqlite`, `.db`, `.bak`, `.wal`, `.shm`, `.py`, `.bat`, `.env`, `/backups/`, `/protected_uploads/`, `/.venv/`, or `/__pycache__/`.
- All mutating HTTP methods (`POST`, `PUT`, `PATCH`, `DELETE`) require the `X-Demo: local` header.

## Payment Safety & Fraud Prevention

- Trusted supplier payment accounts are never overwritten from extracted invoice data.
- Changing bank details invalidates existing RazorpayX beneficiary mappings until independently re-verified and owner-confirmed.
- Mandatory verification checks (including duplicate detection, budget validation, and trusted account checks) cannot be bypassed by owner approval.
- Unique `X-Payout-Idempotency` UUIDs and partial unique database indexes prevent duplicate payout attempts across retries and concurrent submissions.
- Ambiguous network timeouts keep the budget reserved and require reconciliation before any retry.
