"""RazorpayX Test Mode integration service for VyapaarRakshak.

- Accepts ONLY Test Mode API keys beginning with `rzp_test_`.
- Uses official RazorpayX REST API v1 endpoints: https://api.razorpay.com/v1
- Disables automatic HTTP redirects to prevent credential leakage.
- Never logs, returns, or exposes RAZORPAY_KEY_ID or RAZORPAY_KEY_SECRET.
- Never invents a RazorpayX source account_number / customer identifier.
- Does NOT initiate any payouts automatically.
"""
from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).parent / ".env", override=False)
except Exception:
    pass

RAZORPAY_API_BASE = "https://api.razorpay.com/v1"
DEFAULT_TIMEOUT_SECONDS = 20


class RazorpayError(Exception):
    """Sanitized RazorpayX API error containing HTTP status and safe message."""

    def __init__(self, status_code: int, message: str, code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP 3xx redirects so Basic Auth credentials never leave api.razorpay.com."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise RazorpayError(
            int(code),
            "Blocked unexpected HTTP redirect from Razorpay API endpoint.",
            code="redirect_blocked",
        )


_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def _sanitize_text(text: str, key_id: str = "", key_secret: str = "") -> str:
    cleaned = str(text or "")
    acct = (os.getenv("RAZORPAYX_ACCOUNT_NUMBER") or "").strip()
    for secret in (key_id, key_secret, acct):
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = re.sub(r"rzp_(?:test|live)_[A-Za-z0-9]+", "[REDACTED_KEY_ID]", cleaned)
    cleaned = re.sub(r"(?i)(authorization|key_secret|secret|account_number)\s*[:=]\s*\S+", r"\1=[REDACTED]", cleaned)
    return cleaned.strip()[:400]


def load_test_credentials() -> tuple[str, str]:
    """Validate and return (key_id, key_secret) strictly enforcing Test Mode (`rzp_test_`)."""
    key_id = (os.getenv("RAZORPAY_KEY_ID") or "").strip()
    key_secret = (os.getenv("RAZORPAY_KEY_SECRET") or "").strip()
    if not key_id or not key_secret:
        raise RazorpayError(
            0,
            "Missing Razorpay credentials. Set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in .env.",
            code="missing_credentials",
        )
    if not key_id.startswith("rzp_test_"):
        raise RazorpayError(
            0,
            "Refusing to run: RAZORPAY_KEY_ID must begin with 'rzp_test_'. "
            "Live/production keys are strictly rejected.",
            code="live_key_rejected",
        )
    return key_id, key_secret


def is_test_mode_configured() -> bool:
    try:
        load_test_credentials()
        return True
    except RazorpayError:
        return False


def get_configured_account_number() -> str | None:
    """Return optional RazorpayX source account_number / customer identifier from .env (never invented)."""
    val = (os.getenv("RAZORPAYX_ACCOUNT_NUMBER") or "").strip()
    return val or None


def _safe_error_message(status_code: int, body_text: str, key_id: str, key_secret: str) -> tuple[str, str | None]:
    code: str | None = None
    msg = ""
    try:
        parsed = json.loads(body_text) if body_text else {}
        if isinstance(parsed, dict):
            err = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
            code = str(err.get("code") or "").strip() or None
            msg = str(err.get("description") or err.get("message") or "").strip()
    except Exception:
        msg = body_text

    if not msg:
        defaults = {
            400: "Bad request. Check required fields or RazorpayX account configuration.",
            401: "Authentication failed. Verify RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in .env.",
            403: "Access forbidden. This Razorpay account may not have RazorpayX API access enabled.",
            404: "Requested resource not found or endpoint not enabled on this account.",
        }
        msg = defaults.get(status_code, f"Razorpay API returned HTTP {status_code}.")

    return _sanitize_text(msg, key_id, key_secret), code


def _request(
    method: str,
    path: str,
    *,
    query: dict[str, str | int] | None = None,
    payload: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[int, dict[str, Any]]:
    key_id, key_secret = load_test_credentials()
    if not path.startswith("/"):
        path = "/" + path
    url = RAZORPAY_API_BASE + path
    if query:
        url += "?" + urllib.parse.urlencode({k: str(v) for k, v in query.items()})

    if not url.startswith(RAZORPAY_API_BASE + "/"):
        raise RazorpayError(0, "Blocked unexpected Razorpay API URL.", code="blocked_url")

    token = base64.b64encode(f"{key_id}:{key_secret}".encode("utf-8")).decode("ascii")
    headers = {
        "Authorization": f"Basic {token}",
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    data_bytes: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return int(resp.status), parsed if isinstance(parsed, dict) else {}
    except RazorpayError:
        raise
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        msg, code = _safe_error_message(int(exc.code), raw, key_id, key_secret)
        raise RazorpayError(int(exc.code), msg, code=code) from None
    except urllib.error.URLError as exc:
        reason = _sanitize_text(str(exc.reason), key_id, key_secret)
        raise RazorpayError(0, f"Network error contacting Razorpay API: {reason}", code="network_error") from None
    except TimeoutError:
        raise RazorpayError(0, "Timeout waiting for Razorpay API response.", code="timeout") from None
    except Exception as exc:
        reason = _sanitize_text(str(exc), key_id, key_secret)
        raise RazorpayError(0, f"Unexpected Razorpay API error: {reason}", code="unexpected_error") from None


def validate_test_credentials() -> dict[str, Any]:
    """Validate `rzp_test_` credentials using a safe read-only GET /v1/contacts call."""
    status, data = _request("GET", "/contacts", query={"count": 1})
    return {
        "http_status": status,
        "valid": status == 200,
        "mode": "TEST",
        "existing_contacts_returned": len(data.get("items") or []),
    }


def list_contacts(*, count: int = 10, skip: int = 0, reference_id: str | None = None) -> tuple[int, dict[str, Any]]:
    query: dict[str, str | int] = {"count": count, "skip": skip}
    if reference_id and reference_id.strip():
        query["reference_id"] = reference_id.strip()
    return _request("GET", "/contacts", query=query)


def create_contact(
    *,
    name: str,
    email: str | None = None,
    contact: str | None = None,
    contact_type: str = "vendor",
    reference_id: str | None = None,
    notes: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Create a RazorpayX Contact via POST /v1/contacts."""
    payload: dict[str, Any] = {
        "name": name.strip(),
        "type": contact_type.strip(),
    }
    if email and email.strip():
        payload["email"] = email.strip()
    if contact and contact.strip():
        payload["contact"] = contact.strip()
    if reference_id and reference_id.strip():
        payload["reference_id"] = reference_id.strip()
    if notes:
        payload["notes"] = notes
    return _request("POST", "/contacts", payload=payload)


def get_contact(contact_id: str) -> tuple[int, dict[str, Any]]:
    """Fetch a RazorpayX Contact via GET /v1/contacts/{contact_id}."""
    cid = (contact_id or "").strip()
    if not cid:
        raise RazorpayError(400, "contact_id is required.", code="invalid_contact_id")
    return _request("GET", f"/contacts/{urllib.parse.quote(cid, safe='')}")


def list_fund_accounts(*, contact_id: str | None = None, count: int = 10, skip: int = 0) -> tuple[int, dict[str, Any]]:
    query: dict[str, str | int] = {"count": count, "skip": skip}
    if contact_id and contact_id.strip():
        query["contact_id"] = contact_id.strip()
    return _request("GET", "/fund_accounts", query=query)


def create_fund_account(
    *,
    contact_id: str,
    account_holder_name: str,
    account_number: str,
    ifsc: str,
) -> tuple[int, dict[str, Any]]:
    """Create a bank_account Fund Account via POST /v1/fund_accounts."""
    cid = (contact_id or "").strip()
    if not cid:
        raise RazorpayError(400, "contact_id is required.", code="invalid_contact_id")
    payload = {
        "contact_id": cid,
        "account_type": "bank_account",
        "bank_account": {
            "name": account_holder_name.strip(),
            "ifsc": ifsc.strip().upper(),
            "account_number": account_number.strip(),
        },
    }
    return _request("POST", "/fund_accounts", payload=payload)


def get_fund_account(fund_account_id: str) -> tuple[int, dict[str, Any]]:
    """Fetch a Fund Account via GET /v1/fund_accounts/{fund_account_id}."""
    fa_id = (fund_account_id or "").strip()
    if not fa_id:
        raise RazorpayError(400, "fund_account_id is required.", code="invalid_fund_account_id")
    return _request("GET", f"/fund_accounts/{urllib.parse.quote(fa_id, safe='')}")


def get_payout_status(payout_id: str) -> tuple[int, dict[str, Any]]:
    """Fetch a single payout status via GET /v1/payouts/{payout_id}."""
    pid = (payout_id or "").strip()
    if not pid:
        raise RazorpayError(400, "payout_id is required.", code="invalid_payout_id")
    return _request("GET", f"/payouts/{urllib.parse.quote(pid, safe='')}")


def list_payouts(*, account_number: str | None = None, count: int = 5) -> tuple[int, dict[str, Any]]:
    """List payouts via GET /v1/payouts. Requires a valid RAZORPAYX_ACCOUNT_NUMBER (never invented)."""
    acct = (account_number or get_configured_account_number() or "").strip()
    if not acct:
        raise RazorpayError(
            0,
            "RAZORPAYX_ACCOUNT_NUMBER is not set in .env. "
            "Copy your RazorpayX Current Account or RazorpayX Lite Customer Identifier from the RazorpayX Dashboard.",
            code="missing_account_number",
        )
    return _request("GET", "/payouts", query={"account_number": acct, "count": count})


# Authoritative RazorpayX payout status classification.
# ONLY 'processed' represents successful completion.
_SUCCESS_STATUSES = {"processed"}
_PENDING_STATUSES = {"queued", "pending", "processing"}
_FAILED_STATUSES = {"rejected", "cancelled", "failed"}
_REVERSED_STATUSES = {"reversed"}


def mask_account_number(account_number: str | None) -> str:
    raw = str(account_number or "").strip()
    if not raw:
        return "—"
    if len(raw) <= 4:
        return "X" * len(raw)
    return "X" * (len(raw) - 4) + raw[-4:]


def classify_payout_status(provider_status: str | None) -> str:
    """Map RazorpayX payout status to safe internal state.

    Never treats 'queued', 'pending', or 'processing' as successful — only 'processed'.
    Unknown or ambiguous statuses map to 'needs_review'.
    """
    st = str(provider_status or "").strip().lower()
    if st in _SUCCESS_STATUSES:
        return "succeeded"
    if st in _REVERSED_STATUSES:
        return "reversed"
    if st in _FAILED_STATUSES:
        return "failed"
    if st in _PENDING_STATUSES:
        return "processing"
    return "needs_review"


def verify_contact_and_fund_account(contact_id: str, fund_account_id: str) -> dict[str, Any]:
    """Fetch contact and fund account and verify both are active and linked to each other."""
    c_status, contact = get_contact(contact_id)
    if not contact.get("active"):
        raise RazorpayError(409, f"Contact {contact_id} is not active.", code="contact_inactive")

    fa_status, fund_account = get_fund_account(fund_account_id)
    if not fund_account.get("active"):
        raise RazorpayError(409, f"Fund account {fund_account_id} is not active.", code="fund_account_inactive")

    linked_contact = str(fund_account.get("contact_id") or "").strip()
    if linked_contact != contact_id.strip():
        raise RazorpayError(
            409,
            f"Fund account {fund_account_id} does not belong to contact {contact_id}.",
            code="contact_fund_account_mismatch",
        )

    bank = fund_account.get("bank_account") if isinstance(fund_account.get("bank_account"), dict) else {}
    vpa = fund_account.get("vpa") if isinstance(fund_account.get("vpa"), dict) else {}
    masked_acc = mask_account_number(bank.get("account_number")) if bank else (str(vpa.get("address") or "—"))
    masked_ifsc = str(bank.get("ifsc") or "—") if bank else "—"

    return {
        "contact_http_status": c_status,
        "fund_account_http_status": fa_status,
        "contact_id": contact.get("id"),
        "contact_name": contact.get("name"),
        "contact_active": bool(contact.get("active")),
        "fund_account_id": fund_account.get("id"),
        "fund_account_type": fund_account.get("account_type"),
        "fund_account_active": bool(fund_account.get("active")),
        "beneficiary_name": bank.get("name") or contact.get("name"),
        "masked_account": masked_acc,
        "ifsc": masked_ifsc,
        "masked_summary": f"{bank.get('name') or contact.get('name')} | {masked_acc}" + (f" ({masked_ifsc})" if bank else ""),
    }


def reconcile_payout(payout_id: str) -> dict[str, Any]:
    """Fetch authoritative payout status via GET /v1/payouts/{payout_id}."""
    http_status, data = get_payout_status(payout_id)
    provider_status = str(data.get("status") or "unknown").strip().lower()
    internal_status = classify_payout_status(provider_status)
    failure_reason = None
    if isinstance(data.get("failure_reason"), str) and data["failure_reason"].strip():
        failure_reason = _sanitize_text(data["failure_reason"].strip())
    elif isinstance(data.get("status_details"), dict):
        desc = str(data["status_details"].get("description") or "").strip()
        if desc and internal_status in ("failed", "reversed", "needs_review"):
            failure_reason = _sanitize_text(desc)

    return {
        "http_status": http_status,
        "payout_id": data.get("id") or payout_id,
        "fund_account_id": data.get("fund_account_id"),
        "amount_paise": int(data["amount"]) if isinstance(data.get("amount"), int) else None,
        "currency": str(data.get("currency") or "").upper() or None,
        "mode": str(data.get("mode") or "").upper() or None,
        "provider_status": provider_status,
        "internal_status": internal_status,
        "transaction_reference": str(data.get("utr") or "").strip() or None,
        "failure_reason": failure_reason,
    }


def create_payout(
    *,
    fund_account_id: str,
    amount_paise: int,
    idempotency_key: str,
    currency: str = "INR",
    mode: str = "IMPS",
    purpose: str = "vendor bill",
    queue_if_low_balance: bool = False,
    reference_id: str | None = None,
    narration: str | None = None,
    notes: dict[str, str] | None = None,
    account_number: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Create a RazorpayX Test Mode payout via POST /v1/payouts with mandatory X-Payout-Idempotency."""
    # Enforce Test Mode before any payout request.
    load_test_credentials()

    acct = (account_number or get_configured_account_number() or "").strip()
    if not acct:
        raise RazorpayError(
            0,
            "RAZORPAYX_ACCOUNT_NUMBER is not set in .env.",
            code="missing_account_number",
        )
    idem = (idempotency_key or "").strip()
    if not idem or len(idem) < 8:
        raise RazorpayError(400, "A unique UUID X-Payout-Idempotency key is required.", code="missing_idempotency_key")
    if isinstance(amount_paise, bool) or not isinstance(amount_paise, int) or amount_paise <= 0:
        raise RazorpayError(400, "amount_paise must be a positive integer.", code="invalid_amount")

    fa_id = (fund_account_id or "").strip()
    if not fa_id:
        raise RazorpayError(400, "fund_account_id is required.", code="invalid_fund_account_id")

    payload: dict[str, Any] = {
        "account_number": acct,
        "fund_account_id": fa_id,
        "amount": amount_paise,
        "currency": currency.strip().upper(),
        "mode": mode.strip().upper(),
        "purpose": purpose.strip().lower(),
        "queue_if_low_balance": bool(queue_if_low_balance),
    }
    if reference_id and reference_id.strip():
        payload["reference_id"] = reference_id.strip()[:40]
    if narration and narration.strip():
        payload["narration"] = narration.strip()[:30]
    if notes:
        payload["notes"] = notes

    return _request(
        "POST",
        "/payouts",
        payload=payload,
        extra_headers={"X-Payout-Idempotency": idem},
    )
