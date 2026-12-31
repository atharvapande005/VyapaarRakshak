"""Manual diagnostic script for RazorpayX Test Mode integration.

Run manually with:
    python test_razorpay_connection.py

Checks:
1. Validates Test Mode credentials (`rzp_test_` prefix required).
2. Checks/creates synthetic contact 'Maharashtra Agro Traders' (reference TESTSUPPLIER001).
3. Fetches the contact back via GET /v1/contacts/{id}.
4. Checks Fund Account API access and tests synthetic bank fund account creation/fetch.
5. Checks Payout API access (read-only GET /v1/payouts) WITHOUT initiating any payout.
   Never invents a RazorpayX customer identifier / account_number.
6. Never prints credentials.
"""
from __future__ import annotations

import sys

from razorpay_service import (
    RazorpayError,
    create_contact,
    create_fund_account,
    get_configured_account_number,
    get_contact,
    get_fund_account,
    list_contacts,
    list_fund_accounts,
    list_payouts,
    validate_test_credentials,
)

# Synthetic supplier test data only (no real banking information).
SUPPLIER_NAME = "Maharashtra Agro Traders"
REFERENCE_ID = "TESTSUPPLIER001"
TEST_EMAIL = "test.supplier@example.com"
TEST_PHONE = "9876543210"
# Officially documented Razorpay synthetic test bank account format.
TEST_BANK_ACCOUNT = "112233445566"
TEST_BANK_IFSC = "HDFC0001234"


def _print_err(label: str, exc: RazorpayError) -> None:
    suffix = f" ({exc.code})" if exc.code else ""
    print(f"[{label}] HTTP {exc.status_code}{suffix}: {exc.message}")


def main() -> int:
    # 1. Credential validation (strictly rzp_test_).
    try:
        cred = validate_test_credentials()
        print(f"[Credentials] OK | HTTP {cred['http_status']} | Mode: {cred['mode']}")
    except RazorpayError as exc:
        _print_err("Credentials", exc)
        return 1

    # 2. Check existing contact or create synthetic contact.
    contact_id: str | None = None
    try:
        status, listed = list_contacts(reference_id=REFERENCE_ID, count=5)
        items = listed.get("items") or []
        if items:
            c = items[0]
            contact_id = c.get("id")
            print(f"[Contact GET list] Existing contact found | HTTP {status} | ID: {contact_id} | Name: {c.get('name')}")
    except RazorpayError as exc:
        _print_err("Contact GET list", exc)

    if not contact_id:
        try:
            status, created = create_contact(
                name=SUPPLIER_NAME,
                email=TEST_EMAIL,
                contact=TEST_PHONE,
                contact_type="vendor",
                reference_id=REFERENCE_ID,
                notes={"environment": "test_mode", "synthetic": "true"},
            )
            contact_id = created.get("id")
            print(f"[Contact CREATE] HTTP {status} | ID: {contact_id} | Name: {created.get('name')} | Type: {created.get('type')}")
        except RazorpayError as exc:
            _print_err("Contact CREATE", exc)
            return 1

    # 3. Fetch contact back via GET /v1/contacts/{id}.
    try:
        status, fetched = get_contact(str(contact_id))
        print(f"[Contact FETCH] HTTP {status} | ID: {fetched.get('id')} | Name: {fetched.get('name')} | Active: {fetched.get('active')}")
    except RazorpayError as exc:
        _print_err("Contact FETCH", exc)
        return 1

    # 4. Fund Accounts API access check.
    fa_id: str | None = None
    try:
        status, fa_list = list_fund_accounts(contact_id=str(contact_id), count=5)
        items = fa_list.get("items") or []
        print(f"[Fund Account GET list] Access OK | HTTP {status} | Count: {len(items)}")
        if items:
            fa_id = items[0].get("id")
    except RazorpayError as exc:
        _print_err("Fund Account GET list", exc)

    if not fa_id:
        try:
            status, fa = create_fund_account(
                contact_id=str(contact_id),
                account_holder_name=SUPPLIER_NAME,
                account_number=TEST_BANK_ACCOUNT,
                ifsc=TEST_BANK_IFSC,
            )
            fa_id = fa.get("id")
            print(f"[Fund Account CREATE] Access OK | HTTP {status} | ID: {fa_id} | Type: {fa.get('account_type')}")
        except RazorpayError as exc:
            _print_err("Fund Account CREATE", exc)

    if fa_id:
        try:
            status, fa_fetched = get_fund_account(str(fa_id))
            print(f"[Fund Account FETCH] HTTP {status} | ID: {fa_fetched.get('id')} | Active: {fa_fetched.get('active')}")
        except RazorpayError as exc:
            _print_err("Fund Account FETCH", exc)

    # 5. Payouts API read-only access check (NO payout initiated).
    acct_num = get_configured_account_number()
    if acct_num:
        try:
            status, payouts = list_payouts(account_number=acct_num, count=5)
            print(f"[Payouts GET list] Access OK | HTTP {status} | Count: {len(payouts.get('items') or [])}")
        except RazorpayError as exc:
            _print_err("Payouts GET list", exc)
    else:
        print(
            "[Payouts GET list] SKIPPED: RAZORPAYX_ACCOUNT_NUMBER is not set in .env.\n"
            "  The RazorpayX source account number / Customer Identifier is NOT invented by this script.\n"
            "  Copy it from the RazorpayX Dashboard (Banking / Account Details) and set RAZORPAYX_ACCOUNT_NUMBER in .env."
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
