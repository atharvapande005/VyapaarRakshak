"""Manual ₹10 RazorpayX Test Mode sandbox payout diagnostic for VyapaarRakshak.

Default execution is strictly READ-ONLY:
    python test_razorpay_payout.py

To explicitly initiate the ₹10 (1000 paise) synthetic test payout:
    python test_razorpay_payout.py --execute-test

Safety guarantees:
- Rejects any key not starting with `rzp_test_`.
- Verifies contact & fund account are active and belong to each other.
- Persists X-Payout-Idempotency UUID and request state BEFORE sending POST /v1/payouts.
- Refuses to send a duplicate payout on repeated execution or ambiguous timeouts.
- Never treats 'queued', 'pending', or 'processing' as successful (only 'processed').
- Never prints API keys, secrets, or account numbers.
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
import uuid
from pathlib import Path
from typing import Any

import os
import razorpay_service

# Synthetic supplier details (Test Mode only). Set via environment variables for live sandbox diagnostics.
SUPPLIER_NAME = "Maharashtra Agro Traders"
CONTACT_ID = os.getenv("RAZORPAYX_TEST_CONTACT_ID", "cont_EXAMPLE000001")
FUND_ACCOUNT_ID = os.getenv("RAZORPAYX_TEST_FUND_ACCOUNT_ID", "fa_EXAMPLE000001")
AMOUNT_PAISE = 1000  # ₹10.00
CURRENCY = "INR"
MODE = "IMPS"
PURPOSE = "vendor bill"
QUEUE_IF_LOW_BALANCE = False

DEFAULT_STATE_PATH = Path(__file__).parent / "backups" / "razorpay_payout_diagnostic_state.json"


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _load_state(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _print_payout_summary(http_status: int, data: dict[str, Any]) -> None:
    raw_status = str(data.get("status") or "unknown").lower()
    internal = razorpay_service.classify_payout_status(raw_status)
    amount_p = data.get("amount")
    amount_str = f"₹{int(amount_p) / 100:.2f} ({amount_p} paise)" if isinstance(amount_p, int) else "N/A"
    utr = data.get("utr") or "Not assigned"
    err_desc = ""
    if isinstance(data.get("failure_reason"), str) and data["failure_reason"].strip():
        err_desc = data["failure_reason"].strip()
    elif isinstance(data.get("status_details"), dict):
        err_desc = str(data["status_details"].get("description") or "").strip()

    print(f"HTTP Status: {http_status}")
    print(f"Payout ID: {data.get('id') or 'N/A'}")
    print(f"Amount: {amount_str}")
    print(f"Supplier Name: {SUPPLIER_NAME}")
    print(f"Payment Status: {raw_status} (internal: {internal})")
    print(f"Transaction Reference: {utr}")
    if err_desc:
        print(f"Error Description: {err_desc}")


def run_diagnostic(*, execute_test: bool = False, state_path: Path = DEFAULT_STATE_PATH) -> int:
    # 1. Strictly enforce Test Mode credentials.
    try:
        razorpay_service.load_test_credentials()
    except razorpay_service.RazorpayError as exc:
        print(f"[Credentials] HTTP {exc.status_code} ({exc.code}): {exc.message}")
        return 1

    # 2. Verify contact & fund account are active and belong to each other.
    try:
        ver = razorpay_service.verify_contact_and_fund_account(CONTACT_ID, FUND_ACCOUNT_ID)
        print(
            f"[Verification] OK | Contact HTTP {ver['contact_http_status']} ({ver['contact_id']}, active={ver['contact_active']}) | "
            f"Fund Account HTTP {ver['fund_account_http_status']} ({ver['fund_account_id']}, type={ver['fund_account_type']}, active={ver['fund_account_active']})"
        )
    except razorpay_service.RazorpayError as exc:
        print(f"[Verification] HTTP {exc.status_code} ({exc.code}): {exc.message}")
        return 1

    # 3. Check persisted idempotency / payout state before doing anything mutating.
    existing = _load_state(state_path)
    if existing and existing.get("payout_id"):
        print(f"[Idempotency] Existing payout recorded ({existing['payout_id']}). Running read-only GET status check...")
        try:
            http_status, data = razorpay_service.get_payout_status(str(existing["payout_id"]))
            existing["last_checked_at"] = _utc_now()
            existing["last_status"] = data.get("status")
            _save_state(state_path, existing)
            _print_payout_summary(http_status, data)
            return 0
        except razorpay_service.RazorpayError as exc:
            print(f"[Status Check] HTTP {exc.status_code} ({exc.code}): {exc.message}")
            return 1

    if not execute_test:
        print("[Mode] READ-ONLY diagnostic complete. No payout initiated.")
        if existing and existing.get("idempotency_key"):
            print(
                f"[Warning] A prior attempt was persisted (status={existing.get('state')}, "
                f"idempotency_key={existing.get('idempotency_key')}) without a confirmed payout_id. "
                "Check the RazorpayX Test Dashboard before retrying."
            )
        else:
            print("To execute the ₹10.00 sandbox payout explicitly, re-run with: python test_razorpay_payout.py --execute-test")
        return 0

    # Refuse to blindly generate a new idempotency key if an ambiguous prior attempt exists.
    if existing and existing.get("idempotency_key") and existing.get("state") in ("initiated", "ambiguous"):
        print(
            f"[Blocked] A previous payout attempt ({existing.get('idempotency_key')}) is still in state '{existing.get('state')}'. "
            "Refusing to create a duplicate payout. Verify status in RazorpayX Test Dashboard first."
        )
        return 1

    # Preserve any prior definitively failed (no payout_id) request for audit before starting a corrected attempt.
    history: list[dict[str, Any]] = []
    if existing:
        prior_hist = existing.get("history")
        if isinstance(prior_hist, list):
            history = list(prior_hist)
        archived = {k: v for k, v in existing.items() if k != "history"}
        if existing.get("state") == "failed" and not existing.get("payout_id"):
            print(
                f"[Audit] Preserving prior rejected request ({existing.get('idempotency_key')}, "
                f"error={existing.get('error_code')}: {existing.get('error_message')}). "
                "No payout was created by that request."
            )
            history.append(archived)

    # 4. Persist UUID idempotency key and request metadata BEFORE calling POST /v1/payouts.
    idem_key = str(uuid.uuid4())
    state_record: dict[str, Any] = {
        "idempotency_key": idem_key,
        "contact_id": CONTACT_ID,
        "fund_account_id": FUND_ACCOUNT_ID,
        "supplier_name": SUPPLIER_NAME,
        "amount_paise": AMOUNT_PAISE,
        "currency": CURRENCY,
        "mode": MODE,
        "purpose": PURPOSE,
        "queue_if_low_balance": QUEUE_IF_LOW_BALANCE,
        "state": "initiated",
        "payout_id": None,
        "created_at": _utc_now(),
    }
    if history:
        state_record["history"] = history
    _save_state(state_path, state_record)
    print(f"[Idempotency] Persisted key {idem_key} before sending request.")

    # 5. Execute POST /v1/payouts (Test Mode only).
    try:
        http_status, created = razorpay_service.create_payout(
            fund_account_id=FUND_ACCOUNT_ID,
            amount_paise=AMOUNT_PAISE,
            idempotency_key=idem_key,
            currency=CURRENCY,
            mode=MODE,
            purpose=PURPOSE,
            queue_if_low_balance=QUEUE_IF_LOW_BALANCE,
            reference_id=f"VRDIAG-{idem_key[:8].upper()}",
            narration="VyapaarRakshak test",
            notes={"synthetic": "true", "diagnostic": "true"},
        )
        payout_id = created.get("id")
        state_record["payout_id"] = payout_id
        state_record["state"] = "submitted"
        state_record["initial_status"] = created.get("status")
        state_record["submitted_at"] = _utc_now()
        _save_state(state_path, state_record)
        print("[Payout CREATE] Request accepted:")
        _print_payout_summary(http_status, created)
    except razorpay_service.RazorpayError as exc:
        # Mark ambiguous on network/timeout/5xx so subsequent runs refuse blind retry.
        if exc.status_code == 0 or exc.status_code >= 500:
            state_record["state"] = "ambiguous"
        else:
            state_record["state"] = "failed"
        state_record["error_code"] = exc.code
        state_record["error_message"] = exc.message
        state_record["updated_at"] = _utc_now()
        _save_state(state_path, state_record)
        print(f"[Payout CREATE] HTTP {exc.status_code} ({exc.code}): {exc.message}")
        return 1

    # 6. Verify status via GET /v1/payouts/{payout_id}.
    if payout_id:
        try:
            g_status, fetched = razorpay_service.get_payout_status(str(payout_id))
            state_record["last_status"] = fetched.get("status")
            state_record["last_checked_at"] = _utc_now()
            _save_state(state_path, state_record)
            print("[Payout VERIFY] GET status check:")
            _print_payout_summary(g_status, fetched)
        except razorpay_service.RazorpayError as exc:
            print(f"[Payout VERIFY] HTTP {exc.status_code} ({exc.code}): {exc.message}")
            return 1

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="RazorpayX Test Mode ₹10 payout diagnostic")
    parser.add_argument(
        "--execute-test",
        action="store_true",
        help="Explicitly initiate the ₹10.00 synthetic sandbox payout (default is read-only).",
    )
    args = parser.parse_args()
    return run_diagnostic(execute_test=args.execute_test)


if __name__ == "__main__":
    sys.exit(main())
