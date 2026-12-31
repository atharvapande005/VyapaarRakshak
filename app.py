"""VyapaarRakshak V2 FastAPI backend backed by relational SQLite storage.

All monetary values are persisted as integer paise (1 INR = 100 paise) using
precise Decimal arithmetic for recalculations and validation.
No external payment gateways are used; payouts operate strictly in an isolated
local simulated ledger. Never overwrites trusted supplier accounts from an
uploaded invoice.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

import database
import evaluation_engine
import razorpay_service
from pdf_receipt import generate_payment_receipt_pdf
from database import (
    UNIT_OPTIONS,
    calc_line_total_paise,
    canonical_inv,
    canonical_product,
    canonical_unit,
    fmt_qty,
    format_supplier_code,
    paise_to_rupees,
    quantize_qty,
    rupees_to_paise,
    today_iso,
    utc_now,
)
from reader import (
    DEFAULT_GEMINI_MODEL,
    extract,
    extract_structured_invoice,
    gemini_configured,
    gemini_sdk_installed,
    get_gemini_model,
    norm,
    ocr,
    parse,
    render_document_page_png,
)

root = Path(__file__).parent
db = root / "shop.sqlite3"
uploads_dir = root / "protected_uploads"
week = [(root / "examples" / f"bill-{i}.txt").read_text(encoding="utf8") for i in range(1, 9)]

def _external_payouts_disabled() -> bool:
    """Block external RazorpayX payouts in cloud deployments until auth is implemented."""
    return bool(
        os.getenv("VERCEL")
        or os.getenv("DISABLE_EXTERNAL_PAYOUTS", "").strip().lower() in ("1", "true", "yes")
    )


def _cloud_uploads_disabled() -> bool:
    """Disable local filesystem document uploads in cloud deployments until persistent object storage is configured."""
    return bool(
        os.getenv("VERCEL")
        or os.getenv("DISABLE_CLOUD_UPLOADS", "").strip().lower() in ("1", "true", "yes")
    )


_ALLOWED_HOSTS = ["127.0.0.1", "localhost", "testserver"]
if os.getenv("VERCEL"):
    _ALLOWED_HOSTS.append("*.vercel.app")
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=_ALLOWED_HOSTS)

_FORBIDDEN_SUFFIXES = (".sqlite3", ".sqlite", ".db", ".bak", ".wal", ".shm", ".py", ".bat", ".env")


@app.middleware("http")
async def security_guard(request: Request, call_next):
    path_lower = request.url.path.lower()
    if any(seg in path_lower for seg in ("/backups/", "/protected_uploads/", "/.venv/", "/__pycache__/")) or path_lower.endswith(_FORBIDDEN_SUFFIXES):
        return JSONResponse({"detail": "Not found"}, 404)
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.headers.get("x-demo") != "local":
        return JSONResponse({"detail": "Local app only"}, 403)
    return await call_next(request)


def ensure_db() -> None:
    database.init_db(db)


def require(ok: Any, detail: str = "State changed or invalid action. Refresh the page.", status_code: int = 409) -> None:
    if not ok:
        raise HTTPException(status_code, detail)


def _format_inr(paise: int) -> str:
    rupees = paise_to_rupees(paise)
    if isinstance(rupees, int):
        return f"₹{rupees:,}"
    return f"₹{rupees:,.2f}"


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _validate_phone(phone: str | None) -> str | None:
    if phone is None or not phone.strip():
        return None
    cleaned = phone.strip()
    digits = re.sub(r"\D", "", cleaned)
    if not (7 <= len(digits) <= 15):
        raise ValueError("Mobile number must contain between 7 and 15 digits.")
    return cleaned


def _validate_email(email: str | None) -> str | None:
    if email is None or not email.strip():
        return None
    cleaned = email.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", cleaned):
        raise ValueError("Enter a valid email address.")
    return cleaned


def _validate_qty(value: float | int | str | Decimal, allow_zero: bool = False) -> Decimal:
    try:
        q = quantize_qty(value)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if allow_zero:
        require(q >= 0, "Quantity cannot be negative.", 400)
    else:
        require(q > 0, "Quantity must be greater than zero.", 400)
    return q


def _rotate_version(con: sqlite3.Connection, shop_id: int) -> str:
    version = uuid.uuid4().hex
    con.execute(
        "UPDATE app_state SET version = ?, updated_at = ? WHERE shop_id = ?",
        (version, utc_now(), shop_id),
    )
    return version


def _get_po_with_account(con: sqlite3.Connection, shop_id: int, po_id: int) -> sqlite3.Row | None:
    return con.execute(
        """
        SELECT po.*, s.name AS supplier_name, s.normalized_name AS supplier_norm,
               s.supplier_code, s.status AS supplier_status,
               s.verification_status AS supplier_verification_status,
               sa.account_ref AS trusted_account_ref, sa.is_trusted AS account_is_trusted,
               sa.verification_status AS account_verification_status,
               sa.independent_check_ref, sa.owner_confirmed_at,
               sa.razorpay_contact_id, sa.razorpay_fund_account_id,
               sa.razorpay_mapping_status, sa.razorpay_verification_status,
               sa.razorpay_verified_at, sa.razorpay_owner_confirmed_at,
               sa.razorpay_beneficiary_masked
        FROM purchase_orders po
        JOIN suppliers s ON s.id = po.supplier_id
        JOIN supplier_accounts sa ON sa.id = po.trusted_account_id
        WHERE po.shop_id = ? AND po.id = ?
        """,
        (shop_id, po_id),
    ).fetchone()


def _find_order_by_po_and_supplier(
    con: sqlite3.Connection, shop_id: int, po_number: str, supplier_norm: str
) -> sqlite3.Row | None:
    return con.execute(
        """
        SELECT po.*, s.name AS supplier_name, s.normalized_name AS supplier_norm,
               s.supplier_code, s.status AS supplier_status,
               s.verification_status AS supplier_verification_status,
               sa.account_ref AS trusted_account_ref, sa.is_trusted AS account_is_trusted,
               sa.verification_status AS account_verification_status,
               sa.independent_check_ref, sa.owner_confirmed_at,
               sa.razorpay_contact_id, sa.razorpay_fund_account_id,
               sa.razorpay_mapping_status, sa.razorpay_verification_status,
               sa.razorpay_verified_at, sa.razorpay_owner_confirmed_at,
               sa.razorpay_beneficiary_masked
        FROM purchase_orders po
        JOIN suppliers s ON s.id = po.supplier_id
        JOIN supplier_accounts sa ON sa.id = po.trusted_account_id
        WHERE po.shop_id = ? AND po.po_number = ? AND s.normalized_name = ?
        """,
        (shop_id, po_number, supplier_norm),
    ).fetchone()


def _compute_po_receipt_status(con: sqlite3.Connection, po_id: int) -> dict[str, Any]:
    """Compute exact product-level received, damaged, accepted, remaining quantities and delivery status."""
    po_items = con.execute(
        "SELECT * FROM order_items WHERE purchase_order_id = ? ORDER BY line_no ASC, id ASC",
        (po_id,),
    ).fetchall()

    result_items: list[dict[str, Any]] = []
    any_received = False
    any_accepted = False
    any_damaged = False
    all_fully_received = len(po_items) > 0

    for item in po_items:
        item_id = int(item["id"])
        ordered_q = quantize_qty(item["quantity"])
        agg = con.execute(
            """
            SELECT COALESCE(SUM(received_qty), 0) AS total_received,
                   COALESCE(SUM(damaged_qty), 0) AS total_damaged,
                   COALESCE(SUM(accepted_qty), 0) AS total_accepted
            FROM goods_received_items
            WHERE order_item_id = ?
            """,
            (item_id,),
        ).fetchone()
        prev_rec = quantize_qty(agg["total_received"])
        prev_dam = quantize_qty(agg["total_damaged"])
        prev_acc = quantize_qty(agg["total_accepted"])
        remaining = max(Decimal("0"), ordered_q - prev_acc)

        if prev_rec > 0:
            any_received = True
        if prev_acc > 0:
            any_accepted = True
        if prev_dam > 0:
            any_damaged = True

        if prev_acc >= ordered_q and ordered_q > 0:
            d_status = "Fully Received"
        elif prev_acc > 0:
            d_status = "Partially Received"
            all_fully_received = False
        elif prev_dam > 0 and prev_acc == 0:
            d_status = "Rejected"
            all_fully_received = False
        else:
            d_status = "Not Received"
            all_fully_received = False

        result_items.append(
            {
                "id": item_id,
                "order_item_id": item_id,
                "line_no": int(item["line_no"]),
                "item_name": item["item_name"],
                "description": item["description"],
                "sku": item["sku"],
                "unit": item["unit"],
                "ordered_qty": float(ordered_q),
                "ordered_qty_str": fmt_qty(ordered_q),
                "unit_price_paise": int(item["unit_price_paise"]),
                "unit_price": paise_to_rupees(int(item["unit_price_paise"])),
                "line_total_paise": int(item["line_total_paise"]),
                "line_total": paise_to_rupees(int(item["line_total_paise"])),
                "previously_received_qty": float(prev_rec),
                "previously_damaged_qty": float(prev_dam),
                "previously_accepted_qty": float(prev_acc),
                "remaining_qty": float(remaining),
                "delivery_status": d_status,
                "is_legacy_incomplete": bool(item["is_legacy_incomplete"]),
            }
        )

    if not po_items:
        overall = "Not Received"
    elif all_fully_received:
        overall = "Fully Received"
    elif any_accepted:
        overall = "Partially Received"
    elif any_damaged and not any_accepted:
        overall = "Rejected"
    elif not any_received:
        overall = "Not Received"
    else:
        overall = "Partially Received"

    return {
        "items": result_items,
        "overall_status": overall,
    }


def _serialize_order(row: sqlite3.Row, item_count: int | None = None, delivery_status: str | None = None) -> dict[str, Any]:
    total_paise = int(row["total_paise"])
    keys = row.keys()
    return {
        "id": int(row["id"]),
        "po": row["po_number"],
        "po_number": row["po_number"],
        "supplier_id": int(row["supplier_id"]),
        "supplier": row["supplier_name"],
        "supplier_code": row["supplier_code"] if "supplier_code" in keys else format_supplier_code(int(row["supplier_id"])),
        "trusted_account_id": int(row["trusted_account_id"]),
        "account": row["trusted_account_ref"],
        "account_is_trusted": bool(row["account_is_trusted"]) if "account_is_trusted" in keys else True,
        "account_verification_status": row["account_verification_status"] if "account_verification_status" in keys else "verified",
        "amount": paise_to_rupees(total_paise),
        "total_paise": total_paise,
        "status": row["status"],
        "order_date": row["order_date"],
        "expected_date": row["expected_date"],
        "notes": row["notes"],
        "item_count": item_count if item_count is not None else (int(row["item_count"]) if "item_count" in keys else 0),
        "delivery_status": delivery_status,
        "is_demo": bool(row["is_demo"]),
        "settlement": row["settlement_status"] if "settlement_status" in keys else row["status"].title(),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _fetch_orders(con: sqlite3.Connection, shop_id: int, include_demo: bool = True) -> list[dict[str, Any]]:
    demo_clause = "" if include_demo else "AND po.is_demo = 0"
    rows = con.execute(
        f"""
        SELECT po.*, s.name AS supplier_name, s.supplier_code,
               sa.account_ref AS trusted_account_ref,
               sa.is_trusted AS account_is_trusted,
               sa.verification_status AS account_verification_status,
               (SELECT COUNT(*) FROM order_items oi WHERE oi.purchase_order_id = po.id) AS item_count,
               CASE
                   WHEN EXISTS (
                       SELECT 1 FROM payments p
                       WHERE p.purchase_order_id = po.id AND p.status = 'simulated_paid'
                   ) THEN 'Paid'
                   WHEN EXISTS (
                       SELECT 1 FROM approvals a
                       JOIN invoices i ON i.id = a.invoice_id
                       WHERE i.purchase_order_id = po.id AND a.status = 'pending' AND i.status = 'Review' AND i.action = 'approve'
                   ) THEN 'Reserved'
                   ELSE 'Open'
               END AS settlement_status
        FROM purchase_orders po
        JOIN suppliers s ON s.id = po.supplier_id
        JOIN supplier_accounts sa ON sa.id = po.trusted_account_id
        WHERE po.shop_id = ? {demo_clause}
        ORDER BY po.id ASC
        """,
        (shop_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        rec = _compute_po_receipt_status(con, int(r["id"]))
        out.append(_serialize_order(r, delivery_status=rec["overall_status"]))
    return out


def _serialize_invoice_row(row: sqlite3.Row) -> dict[str, Any]:
    amount_paise = int(row["amount_paise"])
    keys = row.keys()
    return {
        "db_id": int(row["id"]),
        "id": row["invoice_number"],
        "invoice_number": row["invoice_number"],
        "supplier_id": row["supplier_id"],
        "purchase_order_id": row["purchase_order_id"],
        "supplier": row["supplier_name_raw"],
        "po": row["po_number_raw"],
        "amount": paise_to_rupees(amount_paise),
        "amount_paise": amount_paise,
        "account": row["claimed_account_ref"],
        "errors": json.loads(row["errors_json"] or "[]"),
        "suggestions": json.loads(row["suggestions_json"] or "[]"),
        "raw": row["raw_text"],
        "day": row["day_label"],
        "status": row["status"],
        "reason": row["reason"],
        "action": row["action"],
        "matching_mode": row["matching_mode"] if "matching_mode" in keys else "legacy_header",
        "three_way_status": row["three_way_status"] if "three_way_status" in keys else "header_only",
        "three_way_report": json.loads(row["three_way_report_json"] or "{}") if "three_way_report_json" in keys else {},
        "document_id": row["document_id"] if "document_id" in keys else None,
        "extraction_method": row["extraction_method"] if "extraction_method" in keys else None,
        "invoice_date": row["invoice_date"] if "invoice_date" in keys else None,
        "currency": row["currency"] if "currency" in keys else "INR",
        "subtotal_paise": row["subtotal_paise"] if "subtotal_paise" in keys else None,
        "tax_paise": row["tax_paise"] if "tax_paise" in keys else None,
        "discount_paise": row["discount_paise"] if "discount_paise" in keys else None,
        "extracted": json.loads(row["extracted_json"] or "{}") if "extracted_json" in keys else {},
        "calculated": json.loads(row["calculated_json"] or "{}") if "calculated_json" in keys else {},
        "uncertain_fields": json.loads(row["uncertain_fields_json"] or "[]") if "uncertain_fields_json" in keys else [],
        "checks": json.loads(row["checks_json"] or "[]") if "checks_json" in keys else [],
        "final_decision_label": row["final_decision_label"] if "final_decision_label" in keys else None,
        "has_corrections": bool(row["has_corrections"]) if "has_corrections" in keys else False,
        "is_legacy_incomplete": bool(row["is_legacy_incomplete"]) if "is_legacy_incomplete" in keys else False,
        "source": row["source"],
        "is_demo": bool(row["is_demo"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _build_desk_state(con: sqlite3.Connection, shop_id: int) -> dict[str, Any]:
    app_state = con.execute("SELECT * FROM app_state WHERE shop_id = ?", (shop_id,)).fetchone()
    budget = database.compute_budget_summary(con, shop_id)

    inv_rows = con.execute("SELECT * FROM invoices WHERE shop_id = ? ORDER BY id ASC", (shop_id,)).fetchall()
    pay_rows = con.execute(
        """
        SELECT p.*, po.po_number
        FROM payments p
        JOIN purchase_orders po ON po.id = p.purchase_order_id
        WHERE p.shop_id = ? AND p.status IN ('simulated_paid', 'succeeded')
        ORDER BY p.id ASC
        """,
        (shop_id,),
    ).fetchall()
    log_rows = con.execute(
        """
        SELECT created_at, day_label, invoice_number, amount_paise, decision, reason
        FROM audit_logs
        WHERE shop_id = ? AND event_type = 'invoice_decision'
        ORDER BY id ASC
        """,
        (shop_id,),
    ).fetchall()

    baseline = json.loads(app_state["baseline_json"]) if app_state and app_state["baseline_json"] else None
    return {
        "limit": paise_to_rupees(budget["limit_paise"]),
        "limit_paise": budget["limit_paise"],
        "approval_threshold": paise_to_rupees(budget["approval_threshold_paise"]),
        "approval_threshold_paise": budget["approval_threshold_paise"],
        "reserve_target": paise_to_rupees(budget["reserve_target_paise"]),
        "reserve_target_paise": budget["reserve_target_paise"],
        "budget_summary": budget,
        "ledger": [
            {
                "id": int(p["id"]),
                "ref": p["payment_ref"],
                "amount": paise_to_rupees(int(p["amount_paise"])),
                "amount_paise": int(p["amount_paise"]),
                "po": p["po_number"],
                "account": p["account_ref_snapshot"],
                "is_demo": bool(p["is_demo"]),
                "paid_at": p["paid_at"],
            }
            for p in pay_rows
        ],
        "rows": [_serialize_invoice_row(r) for r in inv_rows],
        "log": [
            [
                l["created_at"],
                l["day_label"],
                l["invoice_number"],
                paise_to_rupees(int(l["amount_paise"])),
                l["decision"],
                l["reason"],
            ]
            for l in log_rows
        ],
        "baseline": baseline,
        "version": app_state["version"] if app_state else uuid.uuid4().hex,
    }


def _default_checks() -> dict[str, dict[str, str]]:
    return {
        name: {"name": name, "status": "Not Evaluated", "detail": "Not yet evaluated."}
        for name in (
            "Supplier Verification",
            "Payment Account Verification",
            "Purchase Order Matching",
            "Goods Received Matching",
            "Product Price Matching",
            "Duplicate Detection",
            "Budget Validation",
            "Approval Requirement",
        )
    }


def _set_check(checks: dict[str, dict[str, str]], name: str, status: str, detail: str) -> None:
    checks[name] = {"name": name, "status": status, "detail": detail}


def _record_decision(
    con: sqlite3.Connection,
    shop_id: int,
    owner_id: int,
    invoice_id: int,
    *,
    day_label: str,
    invoice_number: str,
    amount_paise: int,
    status: str,
    reason: str,
    action: str | None = None,
    purchase_order_id: int | None = None,
    payment_id: int | None = None,
    matching_mode: str | None = None,
    three_way_status: str | None = None,
    three_way_report: dict[str, Any] | None = None,
    checks: list[dict[str, str]] | None = None,
    final_decision_label: str | None = None,
    is_demo: int = 1,
    event_type: str = "invoice_decision",
) -> None:
    now = utc_now()
    updates = ["status = ?", "reason = ?", "action = ?", "updated_at = ?"]
    params: list[Any] = [status, reason, action, now]
    if matching_mode is not None:
        updates.append("matching_mode = ?")
        params.append(matching_mode)
    if three_way_status is not None:
        updates.append("three_way_status = ?")
        params.append(three_way_status)
    if three_way_report is not None:
        updates.append("three_way_report_json = ?")
        params.append(json.dumps(three_way_report))
    if checks is not None:
        updates.append("checks_json = ?")
        params.append(json.dumps(checks))
    if final_decision_label is not None:
        updates.append("final_decision_label = ?")
        params.append(final_decision_label)
    params.append(invoice_id)
    con.execute(f"UPDATE invoices SET {', '.join(updates)} WHERE id = ?", params)

    database.log_audit(
        con,
        shop_id,
        event_type=event_type,
        decision=status,
        reason=reason,
        invoice_id=invoice_id,
        purchase_order_id=purchase_order_id,
        payment_id=payment_id,
        actor_user_id=owner_id,
        day_label=day_label,
        invoice_number=invoice_number,
        amount_paise=amount_paise,
        metadata={"three_way_status": three_way_status} if three_way_status else None,
        is_demo=is_demo,
        created_at=now,
    )


def _execute_three_way_match(
    con: sqlite3.Connection,
    shop_id: int,
    invoice_row: sqlite3.Row,
    po_row: sqlite3.Row,
    inv_items: list[sqlite3.Row],
) -> dict[str, Any]:
    """Perform product-level three-way matching across order_items, goods_received_items, and invoice_items.

    Never assumes missing invoice items match the PO and never copies PO items into invoice items.
    """
    po_id = int(po_row["id"])
    inv_id = int(invoice_row["id"])
    po_total_paise = int(po_row["total_paise"])
    inv_total_paise = int(invoice_row["amount_paise"])

    receipt_info = _compute_po_receipt_status(con, po_id)
    po_items = receipt_info["items"]

    issues: list[str] = []
    shortages: list[dict[str, Any]] = []
    line_reports: list[dict[str, Any]] = []
    excess_billed_paise = 0
    accepted_value_paise = 0
    calculated_inv_total_paise = 0

    if not po_items or any(it["is_legacy_incomplete"] for it in po_items):
        issues.append("Purchase order lacks complete product-level line items for three-way matching.")
        return {
            "status": "incomplete",
            "po_delivery_status": receipt_info["overall_status"],
            "po_total_paise": po_total_paise,
            "invoice_total_paise": inv_total_paise,
            "calculated_invoice_total_paise": 0,
            "accepted_value_paise": 0,
            "excess_billed_paise": 0,
            "shortages": [],
            "issues": issues,
            "lines": [],
            "can_approve": False,
        }

    # Pre-index PO items by ID and normalized product name
    po_by_id: dict[int, dict[str, Any]] = {it["order_item_id"]: it for it in po_items}
    po_by_name: dict[str, list[dict[str, Any]]] = {}
    for it in po_items:
        key = canonical_product(it["item_name"])
        po_by_name.setdefault(key, []).append(it)

    # Pre-compute previously invoiced quantities on other Paid or reserved-for-approval invoices for this PO
    prev_inv_rows = con.execute(
        """
        SELECT ii.order_item_id, ii.item_name, COALESCE(SUM(ii.quantity), 0) AS qty
        FROM invoice_items ii
        JOIN invoices i ON i.id = ii.invoice_id
        WHERE i.shop_id = ? AND i.purchase_order_id = ? AND i.id != ?
          AND (i.status = 'Paid' OR (i.status = 'Review' AND i.action = 'approve'))
        GROUP BY ii.order_item_id, ii.item_name
        """,
        (shop_id, po_id, inv_id),
    ).fetchall()
    prev_invoiced_by_po_item: dict[int, Decimal] = {}
    for r in prev_inv_rows:
        if r["order_item_id"] is not None:
            pid = int(r["order_item_id"])
            prev_invoiced_by_po_item[pid] = prev_invoiced_by_po_item.get(pid, Decimal("0")) + quantize_qty(r["qty"])

    seen_po_item_ids: set[int] = set()
    for inv_it in inv_items:
        inv_item_id = int(inv_it["id"])
        inv_name = str(inv_it["item_name"]).strip()
        inv_name_norm = canonical_product(inv_name)
        inv_qty = quantize_qty(inv_it["quantity"])
        inv_unit = str(inv_it["unit"])
        inv_price_paise = int(inv_it["unit_price_paise"])
        inv_line_paise = int(inv_it["line_total_paise"])
        expected_line_paise = calc_line_total_paise(inv_qty, inv_price_paise)
        calculated_inv_total_paise += expected_line_paise

        # Match product identity
        matched_po: dict[str, Any] | None = None
        if inv_it["order_item_id"] is not None and int(inv_it["order_item_id"]) in po_by_id:
            matched_po = po_by_id[int(inv_it["order_item_id"])]
        else:
            candidates = po_by_name.get(inv_name_norm, [])
            if len(candidates) == 1:
                matched_po = candidates[0]
            elif len(candidates) > 1:
                msg = f"Ambiguous product match for '{inv_name}' (multiple PO lines share this name)."
                issues.append(msg)
                con.execute(
                    "UPDATE invoice_items SET normalized_item_name = ?, match_status = 'missing_data', match_note = ? WHERE id = ?",
                    (inv_name_norm, msg, inv_item_id),
                )
                line_reports.append(
                    {
                        "invoice_item_id": inv_item_id,
                        "item_name": inv_name,
                        "invoice_qty": float(inv_qty),
                        "unit": inv_unit,
                        "status": "missing_data",
                        "note": msg,
                    }
                )
                continue

        if matched_po is None:
            msg = f"Product mismatch: '{inv_name}' is not on {po_row['po_number']}."
            issues.append(msg)
            con.execute(
                "UPDATE invoice_items SET order_item_id = NULL, normalized_item_name = ?, match_status = 'mismatch', match_note = ? WHERE id = ?",
                (inv_name_norm, msg, inv_item_id),
            )
            line_reports.append(
                {
                    "invoice_item_id": inv_item_id,
                    "item_name": inv_name,
                    "invoice_qty": float(inv_qty),
                    "unit": inv_unit,
                    "invoice_unit_price_paise": inv_price_paise,
                    "status": "mismatch",
                    "note": msg,
                }
            )
            continue

        po_item_id = int(matched_po["order_item_id"])
        seen_po_item_ids.add(po_item_id)
        ord_qty = quantize_qty(matched_po["ordered_qty"])
        acc_qty = quantize_qty(matched_po["previously_accepted_qty"])
        prev_inv_qty = prev_invoiced_by_po_item.get(po_item_id, Decimal("0"))
        po_price_paise = int(matched_po["unit_price_paise"])
        po_unit = str(matched_po["unit"])
        accepted_value_paise += calc_line_total_paise(acc_qty, po_price_paise)

        line_issues: list[str] = []
        line_status = "matched"
        shortage_qty = Decimal("0")
        line_excess_paise = 0

        if canonical_unit(inv_unit) != canonical_unit(po_unit):
            line_issues.append(f"Unit mismatch for {matched_po['item_name']}: PO '{po_unit}' vs invoice '{inv_unit}'.")
            line_status = "mismatch"

        if inv_line_paise != expected_line_paise:
            line_issues.append(
                f"Line total mismatch for {matched_po['item_name']}: expected {_format_inr(expected_line_paise)}, got {_format_inr(inv_line_paise)}."
            )
            line_status = "mismatch"

        if inv_price_paise != po_price_paise:
            line_issues.append(
                f"Unit price mismatch for {matched_po['item_name']}: PO {_format_inr(po_price_paise)} vs invoice {_format_inr(inv_price_paise)}."
            )
            line_status = "price_mismatch"

        if acc_qty <= 0:
            line_issues.append(f"Goods not received for {matched_po['item_name']} (ordered {fmt_qty(ord_qty)} {po_unit}, accepted 0).")
            line_status = "not_received"
            shortage_qty = (prev_inv_qty + inv_qty) - acc_qty
            if shortage_qty > 0:
                line_excess_paise = calc_line_total_paise(shortage_qty, po_price_paise)
                excess_billed_paise += line_excess_paise
                shortages.append(
                    {
                        "item_name": matched_po["item_name"],
                        "unit": po_unit,
                        "ordered_qty": float(ord_qty),
                        "accepted_qty": 0.0,
                        "billed_qty": float(prev_inv_qty + inv_qty),
                        "shortage_qty": float(shortage_qty),
                        "excess_paise": line_excess_paise,
                    }
                )
        elif prev_inv_qty + inv_qty > acc_qty:
            shortage_qty = (prev_inv_qty + inv_qty) - acc_qty
            line_excess_paise = calc_line_total_paise(shortage_qty, po_price_paise)
            excess_billed_paise += line_excess_paise
            if ord_qty > acc_qty:
                line_issues.append(
                    f"Partial delivery: {matched_po['item_name']} shortage of {fmt_qty(shortage_qty)} {po_unit} "
                    f"(accepted {fmt_qty(acc_qty)} / ordered {fmt_qty(ord_qty)}, excess billed {_format_inr(line_excess_paise)})."
                )
                if line_status == "matched":
                    line_status = "partial_delivery"
            else:
                line_issues.append(
                    f"Billed quantity ({fmt_qty(prev_inv_qty + inv_qty)} {po_unit}) exceeds accepted quantity ({fmt_qty(acc_qty)} {po_unit}) for {matched_po['item_name']}."
                )
                if line_status == "matched":
                    line_status = "qty_exceeded"
            shortages.append(
                {
                    "item_name": matched_po["item_name"],
                    "unit": po_unit,
                    "ordered_qty": float(ord_qty),
                    "accepted_qty": float(acc_qty),
                    "billed_qty": float(prev_inv_qty + inv_qty),
                    "shortage_qty": float(shortage_qty),
                    "excess_paise": line_excess_paise,
                }
            )
        elif prev_inv_qty + inv_qty > ord_qty:
            line_issues.append(
                f"Total billed quantity ({fmt_qty(prev_inv_qty + inv_qty)} {po_unit}) exceeds ordered quantity ({fmt_qty(ord_qty)} {po_unit}) for {matched_po['item_name']}."
            )
            if line_status == "matched":
                line_status = "qty_exceeded"

        note = " ".join(line_issues) if line_issues else f"Matched {fmt_qty(inv_qty)} {po_unit} × {_format_inr(po_price_paise)}."
        issues.extend(line_issues)
        con.execute(
            """
            UPDATE invoice_items
            SET order_item_id = ?, normalized_item_name = ?, match_status = ?, match_note = ?
            WHERE id = ?
            """,
            (po_item_id, inv_name_norm, line_status, note, inv_item_id),
        )
        line_reports.append(
            {
                "invoice_item_id": inv_item_id,
                "order_item_id": po_item_id,
                "item_name": matched_po["item_name"],
                "unit": po_unit,
                "ordered_qty": float(ord_qty),
                "accepted_qty": float(acc_qty),
                "previously_invoiced_qty": float(prev_inv_qty),
                "invoice_qty": float(inv_qty),
                "shortage_qty": float(shortage_qty),
                "po_unit_price_paise": po_price_paise,
                "invoice_unit_price_paise": inv_price_paise,
                "po_line_total_paise": int(matched_po["line_total_paise"]),
                "invoice_line_total_paise": inv_line_paise,
                "excess_paise": line_excess_paise,
                "status": line_status,
                "note": note,
            }
        )

    if calculated_inv_total_paise != inv_total_paise:
        issues.append(
            f"Grand total mismatch: sum of invoice items {_format_inr(calculated_inv_total_paise)} vs invoice total {_format_inr(inv_total_paise)}."
        )

    # Check if PO has items completely missing from the invoice (when invoice total claims full PO or partial unverified)
    missing_po_items = [it for it in po_items if it["order_item_id"] not in seen_po_item_ids]
    if missing_po_items and inv_total_paise == po_total_paise:
        missing_names = ", ".join(it["item_name"] for it in missing_po_items)
        issues.append(f"Invoice claims full PO total but omits PO item(s): {missing_names}.")

    if excess_billed_paise > 0:
        issues.insert(0, f"Excess billed amount of {_format_inr(excess_billed_paise)} detected.")

    if not issues:
        # Also include summary of complete delivery
        status = "matched"
    else:
        status = "held"

    return {
        "status": status,
        "po_delivery_status": receipt_info["overall_status"],
        "po_total_paise": po_total_paise,
        "invoice_total_paise": inv_total_paise,
        "calculated_invoice_total_paise": calculated_inv_total_paise,
        "accepted_value_paise": accepted_value_paise,
        "excess_billed_paise": excess_billed_paise,
        "shortages": shortages,
        "issues": issues,
        "lines": line_reports,
        "can_approve": status == "matched",
    }


def _get_shop_provider(con: sqlite3.Connection, shop_id: int) -> str:
    row = con.execute("SELECT payment_provider FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if row and row["payment_provider"] in ("LOCAL_SIMULATION", "RAZORPAYX_TEST"):
        return str(row["payment_provider"])
    return "LOCAL_SIMULATION"


def _apply_razorpay_reconciliation_result(
    con: sqlite3.Connection,
    payment_id: int,
    rec: dict[str, Any],
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """Atomically and idempotently apply an authoritative RazorpayX reconciliation result."""
    pay = con.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    require(pay is not None, "Payment record not found.", 404)
    now = utc_now()
    internal_status = rec["internal_status"]
    provider_status = str(rec.get("provider_status") or "unknown").lower()
    rp_payout_id = rec.get("payout_id") or pay["razorpay_payout_id"]
    tx_ref = rec.get("transaction_reference") or pay["transaction_reference"]
    failure_reason = rec.get("failure_reason")

    # Verify payout identity, amount, beneficiary, and currency before accepting success.
    if internal_status == "succeeded":
        mismatches: list[str] = []
        if rec.get("amount_paise") is not None and int(rec["amount_paise"]) != int(pay["amount_paise"]):
            mismatches.append(f"amount mismatch ({rec['amount_paise']} vs {pay['amount_paise']})")
        if rec.get("fund_account_id") and pay["beneficiary_id"] and str(rec["fund_account_id"]) != str(pay["beneficiary_id"]):
            mismatches.append("fund account mismatch")
        if rec.get("currency") and str(rec["currency"]).upper() != str(pay["currency"]).upper():
            mismatches.append("currency mismatch")
        if mismatches:
            internal_status = "needs_review"
            failure_reason = f"Reconciliation safety hold: {', '.join(mismatches)}."

    # Idempotency guard: if already in the exact same terminal state, only update reconciled_at.
    if pay["status"] in ("succeeded", "failed", "reversed") and pay["status"] == internal_status:
        con.execute("UPDATE payments SET reconciled_at = ?, updated_at = ? WHERE id = ?", (now, now, payment_id))
        return dict(con.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone())

    # Map 'needs_review' to 'processing' at the payments CHECK constraint level so budget stays reserved!
    db_status = "processing" if internal_status == "needs_review" else internal_status

    con.execute(
        """
        UPDATE payments
        SET status = ?, razorpay_payout_id = ?, provider_status = ?, status_code = ?,
            transaction_reference = ?, failure_reason = ?, reconciled_at = ?, updated_at = ?
        WHERE id = ?
        """,
        (db_status, rp_payout_id, provider_status, provider_status.upper(), tx_ref, failure_reason, now, now, payment_id),
    )

    inv_id = int(pay["invoice_id"])
    po_id = int(pay["purchase_order_id"])
    inv = con.execute("SELECT * FROM invoices WHERE id = ?", (inv_id,)).fetchone()

    if internal_status == "succeeded":
        con.execute("UPDATE purchase_orders SET status = 'paid', updated_at = ? WHERE id = ?", (now, po_id))
        reason = (
            f"RazorpayX Test Mode payout {rp_payout_id or pay['reference_id']} confirmed PROCESSED"
            + (f" (UTR: {tx_ref})." if tx_ref else ".")
        )
        if inv:
            con.execute(
                "UPDATE invoices SET status = 'Paid', reason = ?, action = NULL, final_decision_label = 'Payment completed', updated_at = ? WHERE id = ?",
                (reason, now, inv_id),
            )
        database.log_audit(
            con, int(pay["shop_id"]), invoice_id=inv_id, purchase_order_id=po_id, payment_id=payment_id,
            actor_user_id=actor_user_id, event_type="razorpay_payout_completed", decision="Paid",
            reason=reason, invoice_number=inv["invoice_number"] if inv else "",
            amount_paise=int(pay["amount_paise"]), is_demo=0, created_at=now,
        )
    elif internal_status == "processing":
        reason = (
            f"RazorpayX Test Mode payout {rp_payout_id or pay['reference_id']} is {provider_status.upper()}. "
            "Budget remains reserved. In Test Mode, move the payout to Processed on the RazorpayX dashboard or click Refresh Status."
        )
        if inv:
            con.execute(
                "UPDATE invoices SET status = 'Review', reason = ?, action = NULL, final_decision_label = 'Payment processing', updated_at = ? WHERE id = ?",
                (reason, now, inv_id),
            )
    elif internal_status == "needs_review":
        reason = (
            f"RazorpayX Test Mode payout {rp_payout_id or pay['reference_id']} returned unknown/ambiguous status '{provider_status}'. "
            f"{failure_reason or 'Manual review required.'} Budget remains reserved."
        )
        if inv:
            con.execute(
                "UPDATE invoices SET status = 'Review', reason = ?, action = NULL, final_decision_label = 'Needs Review', updated_at = ? WHERE id = ?",
                (reason, now, inv_id),
            )
        database.log_audit(
            con, int(pay["shop_id"]), invoice_id=inv_id, purchase_order_id=po_id, payment_id=payment_id,
            actor_user_id=actor_user_id, event_type="razorpay_payout_review", decision="Needs Review",
            reason=reason, invoice_number=inv["invoice_number"] if inv else "",
            amount_paise=int(pay["amount_paise"]), is_demo=0, created_at=now,
        )
    elif internal_status in ("failed", "reversed"):
        con.execute(
            """
            UPDATE purchase_orders SET status = 'open', updated_at = ?
            WHERE id = ? AND status != 'cancelled'
              AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.purchase_order_id = purchase_orders.id AND p.status IN ('simulated_paid', 'succeeded', 'processing'))
            """,
            (now, po_id),
        )
        label = "Payment reversed" if internal_status == "reversed" else "Payment held"
        reason = (
            f"RazorpayX Test Mode payout {rp_payout_id or pay['reference_id']} is {provider_status.upper()}. "
            f"Budget reservation released. {failure_reason or ''}".strip()
        )
        if inv:
            con.execute(
                "UPDATE invoices SET status = 'Review', reason = ?, action = NULL, final_decision_label = ?, updated_at = ? WHERE id = ?",
                (reason, label, now, inv_id),
            )
        database.log_audit(
            con, int(pay["shop_id"]), invoice_id=inv_id, purchase_order_id=po_id, payment_id=payment_id,
            actor_user_id=actor_user_id, event_type=f"razorpay_payout_{internal_status}", decision=provider_status.upper(),
            reason=reason, invoice_number=inv["invoice_number"] if inv else "",
            amount_paise=int(pay["amount_paise"]), is_demo=0, created_at=now,
        )

    return dict(con.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone())


def _dispatch_reserved_razorpay_payout(payment_id: int, actor_user_id: int | None = None) -> dict[str, Any]:
    """Call RazorpayX Test Mode POST /v1/payouts OUTSIDE SQLite write locks."""
    with database.connection(db) as con:
        pay = con.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
        if not pay or pay["provider"] != "RAZORPAYX_TEST" or pay["status"] != "processing":
            return dict(pay) if pay else {}
        idem_key = str(pay["idempotency_key"])
        ref_id = str(pay["reference_id"])
        fa_id = str(pay["beneficiary_id"])
        amount_paise = int(pay["amount_paise"])
        inv_id = int(pay["invoice_id"])
        po_id = int(pay["purchase_order_id"])
        shop_id = int(pay["shop_id"])

    try:
        http_status, resp = razorpay_service.create_payout(
            fund_account_id=fa_id,
            amount_paise=amount_paise,
            idempotency_key=idem_key,
            currency="INR",
            mode="IMPS",
            purpose="vendor bill",
            queue_if_low_balance=False,
            reference_id=ref_id,
            narration="VyapaarRakshak payout",
            notes={"invoice_id": str(inv_id), "po_id": str(po_id), "mode": "test"},
        )
        rp_payout_id = str(resp.get("id") or "").strip() or None
        init_status = str(resp.get("status") or "processing").strip().lower()
        with database.transaction(db) as con:
            con.execute(
                "UPDATE payments SET razorpay_payout_id = ?, provider_status = ?, status_code = ?, updated_at = ? WHERE id = ?",
                (rp_payout_id, init_status, init_status.upper(), utc_now(), payment_id),
            )
            database.log_audit(
                con, shop_id, invoice_id=inv_id, purchase_order_id=po_id, payment_id=payment_id,
                actor_user_id=actor_user_id, event_type="razorpay_payout_initiated", decision=init_status.upper(),
                reason=f"Initiated RazorpayX Test Mode payout {rp_payout_id or ref_id} (HTTP {http_status}, status {init_status}).",
                amount_paise=amount_paise, is_demo=0,
            )

        # NEVER mark Paid from HTTP 200 alone — confirm via GET /v1/payouts/{payout_id}.
        if rp_payout_id:
            try:
                rec = razorpay_service.reconcile_payout(rp_payout_id)
                with database.transaction(db) as con:
                    return _apply_razorpay_reconciliation_result(con, payment_id, rec, actor_user_id=actor_user_id)
            except razorpay_service.RazorpayError as rec_exc:
                with database.transaction(db) as con:
                    con.execute(
                        "UPDATE payments SET failure_reason = ?, updated_at = ? WHERE id = ?",
                        (f"Status check deferred: {rec_exc.message}", utc_now(), payment_id),
                    )
                    return dict(con.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone())
        with database.connection(db) as con:
            return dict(con.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone())
    except razorpay_service.RazorpayError as exc:
        if exc.status_code == 0 or exc.status_code >= 500:
            # Ambiguous (timeout / network / 5xx): keep reserved, NEVER auto-retry with new UUID.
            with database.transaction(db) as con:
                msg = f"Ambiguous RazorpayX payout result ({exc.code or 'network'}): {exc.message}. Reconcile before retrying."
                con.execute(
                    "UPDATE payments SET status = 'processing', provider_status = 'PENDING_RECONCILIATION', failure_reason = ?, updated_at = ? WHERE id = ?",
                    (msg, utc_now(), payment_id),
                )
                con.execute(
                    "UPDATE invoices SET status = 'Review', reason = ?, action = NULL, final_decision_label = 'Payment processing', updated_at = ? WHERE id = ?",
                    (msg, utc_now(), inv_id),
                )
                database.log_audit(
                    con, shop_id, invoice_id=inv_id, purchase_order_id=po_id, payment_id=payment_id,
                    actor_user_id=actor_user_id, event_type="razorpay_payout_ambiguous", decision="PENDING_RECONCILIATION",
                    reason=msg, amount_paise=amount_paise, is_demo=0,
                )
                return dict(con.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone())
        # Definitive 4xx rejection (no payout created): mark failed and release budget once.
        with database.transaction(db) as con:
            rec = {
                "internal_status": "failed",
                "provider_status": "failed",
                "failure_reason": exc.message,
            }
            return _apply_razorpay_reconciliation_result(con, payment_id, rec, actor_user_id=actor_user_id)


def _dispatch_reserved_payout(payment_id: int, dispatch_provider: str | None, actor_user_id: int | None = None) -> None:
    if dispatch_provider == "RAZORPAYX_TEST":
        _dispatch_reserved_razorpay_payout(payment_id, actor_user_id=actor_user_id)


def _execute_payout(
    con: sqlite3.Connection,
    shop_id: int,
    owner_id: int,
    invoice_row: sqlite3.Row,
    po_row: sqlite3.Row,
    *,
    approved: bool,
    matching_mode: str | None = None,
    three_way_status: str | None = None,
    three_way_report: dict[str, Any] | None = None,
    event_type: str = "invoice_decision",
) -> tuple[int, str | None]:
    """Reserve/execute payout using the shop's configured provider.

    Returns (payment_id, dispatch_provider). Never silently falls back to LOCAL_SIMULATION.
    """
    provider = _get_shop_provider(con, shop_id)
    now = utc_now()
    amount_paise = int(po_row["total_paise"])
    trusted_account_ref = po_row["trusted_account_ref"]
    is_demo = int(invoice_row["is_demo"])
    ref = database.next_payment_ref(con, shop_id)

    if provider == "RAZORPAYX_TEST" and not bool(is_demo):
        if _external_payouts_disabled():
            raise HTTPException(
                403,
                "External RazorpayX payouts are disabled in cloud deployment until secure authentication is implemented.",
            )
        fa_id = po_row["razorpay_fund_account_id"]
        contact_id = po_row["razorpay_contact_id"]
        masked = po_row["razorpay_beneficiary_masked"] or f"{po_row['supplier_name']} | {fa_id}"
        idem_key = str(uuid.uuid4())
        ref_id = f"VR-{int(po_row['id'])}-{uuid.uuid4().hex[:10].upper()}"
        snapshot = json.dumps({
            "supplier_name": po_row["supplier_name"],
            "contact_id": contact_id,
            "fund_account_id": fa_id,
            "masked_summary": masked,
            "account_ref": trusted_account_ref,
        })
        cur = con.execute(
            """
            INSERT INTO payments (
                shop_id, invoice_id, purchase_order_id, supplier_id, trusted_account_id,
                payment_ref, provider, beneficiary_id, idempotency_key, reference_id,
                payment_mode, beneficiary_snapshot_json, amount_paise, currency,
                account_ref_snapshot, status, provider_status, status_code,
                approved_by, is_demo, paid_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'RAZORPAYX_TEST', ?, ?, ?, 'IMPS', ?, ?, 'INR', ?, 'processing', 'INITIATED', 'INITIATED', ?, 0, ?, ?, ?)
            """,
            (
                shop_id, int(invoice_row["id"]), int(po_row["id"]), int(po_row["supplier_id"]),
                int(po_row["trusted_account_id"]), ref, fa_id, idem_key, ref_id, snapshot,
                amount_paise, trusted_account_ref, owner_id, now, now, now,
            ),
        )
        payment_id = int(cur.lastrowid)
        con.execute("UPDATE purchase_orders SET status = 'reserved', updated_at = ? WHERE id = ?", (now, int(po_row["id"])))
        con.execute(
            """
            UPDATE approvals
            SET status = 'approved', decided_by = ?, decided_at = ?, updated_at = ?,
                decision_note = COALESCE(decision_note, 'Owner approved RazorpayX Test Mode payout.')
            WHERE invoice_id = ? AND status = 'pending'
            """,
            (owner_id, now, now, int(invoice_row["id"])),
        )
        reason = f"Reserved budget and initiating RazorpayX Test Mode payout {ref_id} (IMPS) to verified fund account {fa_id}."
        _record_decision(
            con, shop_id, owner_id, int(invoice_row["id"]),
            day_label=invoice_row["day_label"], invoice_number=invoice_row["invoice_number"],
            amount_paise=amount_paise, status="Review", reason=reason, action=None,
            purchase_order_id=int(po_row["id"]), payment_id=payment_id,
            matching_mode=matching_mode, three_way_status=three_way_status,
            three_way_report=three_way_report, final_decision_label="Payment processing",
            is_demo=0, event_type=event_type,
        )
        return payment_id, "RAZORPAYX_TEST"

    # Isolated local simulation ledger (no external payment transport).
    cur = con.execute(
        """
        INSERT INTO payments (
            shop_id, invoice_id, purchase_order_id, supplier_id, trusted_account_id,
            payment_ref, provider, payment_mode, amount_paise, currency, account_ref_snapshot,
            status, provider_status, approved_by, is_demo, paid_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'LOCAL_SIMULATION', 'SIMULATED', ?, 'INR', ?, 'simulated_paid', 'SIMULATED_PAID', ?, ?, ?, ?, ?)
        """,
        (
            shop_id, int(invoice_row["id"]), int(po_row["id"]), int(po_row["supplier_id"]),
            int(po_row["trusted_account_id"]), ref, amount_paise, trusted_account_ref,
            owner_id, is_demo, now, now, now,
        ),
    )
    payment_id = int(cur.lastrowid)
    con.execute("UPDATE purchase_orders SET status = 'paid', updated_at = ? WHERE id = ?", (now, int(po_row["id"])))
    con.execute(
        """
        UPDATE approvals
        SET status = 'approved', decided_by = ?, decided_at = ?, updated_at = ?,
            decision_note = COALESCE(decision_note, 'Owner approved simulated payment.')
        WHERE invoice_id = ? AND status = 'pending'
        """,
        (owner_id, now, now, int(invoice_row["id"])),
    )
    reason = (
        f"Matched {po_row['po_number']} and trusted {trusted_account_ref}. Receipt {ref}."
        + (" Three-way match verified." if three_way_status == "matched" else "")
        + (" Owner approved." if approved else "")
    )
    _record_decision(
        con, shop_id, owner_id, int(invoice_row["id"]),
        day_label=invoice_row["day_label"], invoice_number=invoice_row["invoice_number"],
        amount_paise=amount_paise, status="Paid", reason=reason, action=None,
        purchase_order_id=int(po_row["id"]), payment_id=payment_id,
        matching_mode=matching_mode, three_way_status=three_way_status,
        three_way_report=three_way_report, final_decision_label="Payment completed",
        is_demo=is_demo, event_type=event_type,
    )
    return payment_id, None


def _decide_invoice(
    con: sqlite3.Connection,
    shop_id: int,
    owner_id: int,
    invoice_id: int,
    *,
    approved: bool = False,
    event_type: str = "invoice_decision",
) -> dict[str, Any]:
    inv = con.execute("SELECT * FROM invoices WHERE id = ? AND shop_id = ?", (invoice_id, shop_id)).fetchone()
    require(inv is not None, "Invoice not found.", 404)

    errors = json.loads(inv["errors_json"] or "[]")
    inv_num = inv["invoice_number"]
    sup_raw = inv["supplier_name_raw"]
    po_raw = inv["po_number_raw"]
    claimed_acc = inv["claimed_account_ref"]
    amount_paise = int(inv["amount_paise"])
    day_label = inv["day_label"]
    is_demo = int(inv["is_demo"])
    inv_items = con.execute(
        "SELECT * FROM invoice_items WHERE invoice_id = ? ORDER BY line_no ASC, id ASC", (invoice_id,)
    ).fetchall()
    checks = _default_checks()
    inv_keys = inv.keys()
    is_uploaded_doc = bool(inv["document_id"]) if "document_id" in inv_keys else False
    uncertain_fields = json.loads(inv["uncertain_fields_json"] or "[]") if "uncertain_fields_json" in inv_keys else []

    def stop(
        status: str,
        msg: str,
        action: str | None = None,
        po_id: int | None = None,
        matching_mode: str | None = None,
        three_way_status: str | None = None,
        three_way_report: dict[str, Any] | None = None,
        label: str | None = None,
    ) -> dict[str, Any]:
        final_label = label or (
            "Owner approval required" if action == "approve"
            else "Payment blocked" if status == "Blocked"
            else "Payment held"
        )
        _record_decision(
            con, shop_id, owner_id, invoice_id,
            day_label=day_label, invoice_number=inv_num, amount_paise=amount_paise,
            status=status, reason=msg, action=action, purchase_order_id=po_id,
            matching_mode=matching_mode, three_way_status=three_way_status,
            three_way_report=three_way_report, checks=list(checks.values()),
            final_decision_label=final_label, is_demo=is_demo, event_type=event_type,
        )
        updated = con.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        return _serialize_invoice_row(updated)

    if errors:
        return stop("Review", " ".join(errors), matching_mode="incomplete", three_way_status="incomplete")

    if uncertain_fields and is_uploaded_doc:
        return stop(
            "Review",
            f"Invoice contains uncertain or unreadable field(s): {', '.join(uncertain_fields)}. Request a controlled correction before payment.",
            matching_mode="incomplete",
            three_way_status="incomplete",
        )

    po = _find_order_by_po_and_supplier(con, shop_id, po_raw, sup_raw)
    if not po or po["supplier_status"] != "active":
        _set_check(checks, "Supplier Verification", "Review Required", f"Supplier '{sup_raw or 'Missing'}' or PO '{po_raw or 'Missing'}' not matched.")
        _set_check(checks, "Purchase Order Matching", "Failed", f"No matching active PO found for '{po_raw or 'Missing'}'.")
        return stop("Review", "Unknown supplier or unmatched order.", matching_mode="incomplete", three_way_status="incomplete")

    _set_check(checks, "Supplier Verification", "Passed", f"Matched active supplier {po['supplier_name']}.")
    _set_check(checks, "Purchase Order Matching", "Passed", f"Matched purchase order {po['po_number']}.")

    po_id = int(po["id"])
    con.execute(
        "UPDATE invoices SET supplier_id = ?, purchase_order_id = ? WHERE id = ?",
        (int(po["supplier_id"]), po_id, invoice_id),
    )

    # Duplicate checks (always enforced before anything else)
    existing_payment = con.execute(
        """
        SELECT id, invoice_id, provider, status, provider_status, payment_ref,
               reference_id, transfer_id, razorpay_payout_id
        FROM payments
        WHERE purchase_order_id = ? AND status IN ('simulated_paid', 'succeeded', 'processing')
        """,
        (po_id,),
    ).fetchone()
    if existing_payment:
        same_invoice = int(existing_payment["invoice_id"]) == int(invoice_id)
        pay_status = str(existing_payment["status"])
        pay_prov = str(existing_payment["provider"] or "")
        prov_label = (
            "RazorpayX Test Mode payout" if pay_prov == "RAZORPAYX_TEST"
            else "Local simulation payment" if pay_prov == "LOCAL_SIMULATION"
            else f"{pay_prov} payment" if pay_prov else "Payment"
        )
        ref_tag = existing_payment["razorpay_payout_id"] or existing_payment["reference_id"] or existing_payment["transfer_id"] or existing_payment["payment_ref"]
        if same_invoice and pay_status == "processing":
            proc_msg = f"{prov_label} {ref_tag} is currently processing for this invoice. Budget remains reserved pending confirmation."
            # Preserve originally persisted verification evidence — never overwrite with blank "Not Evaluated" checks!
            existing_checks = json.loads(inv["checks_json"] or "[]") if "checks_json" in inv_keys else []
            if existing_checks:
                con.execute(
                    "UPDATE invoices SET status = 'Review', reason = ?, action = NULL, final_decision_label = 'Payment processing', updated_at = ? WHERE id = ?",
                    (proc_msg, utc_now(), invoice_id),
                )
                updated = con.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
                return _serialize_invoice_row(updated)
            _set_check(checks, "Duplicate Detection", "Passed", f"Active payment {ref_tag} already belongs to this invoice (no duplicate created).")
            return stop("Review", proc_msg, po_id=po_id, label="Payment processing")
        dup_inv = con.execute(
            """
            SELECT id FROM invoices
            WHERE shop_id = ? AND id != ? AND status IN ('Paid', 'Review')
              AND supplier_name_raw = ? AND canonical_invoice_number = ?
            LIMIT 1
            """,
            (shop_id, invoice_id, sup_raw, inv["canonical_invoice_number"]),
        ).fetchone()
        dup_msg = "Duplicate supplier invoice." if dup_inv else (
            f"{prov_label} {ref_tag} is already processing for this order." if pay_status == "processing"
            else "This order is already paid or reserved."
        )
        _set_check(checks, "Duplicate Detection", "Failed", dup_msg)
        return stop("Blocked", dup_msg, po_id=po_id, label="Payment blocked")

    dup_inv = con.execute(
        """
        SELECT id FROM invoices
        WHERE shop_id = ? AND id != ? AND status IN ('Paid', 'Review')
          AND supplier_name_raw = ? AND canonical_invoice_number = ?
        LIMIT 1
        """,
        (shop_id, invoice_id, sup_raw, inv["canonical_invoice_number"]),
    ).fetchone()
    if dup_inv:
        _set_check(checks, "Duplicate Detection", "Failed", "Duplicate supplier invoice detected.")
        return stop("Blocked", "Duplicate supplier invoice.", po_id=po_id, label="Payment blocked")

    dup_po = con.execute(
        """
        SELECT id FROM invoices
        WHERE shop_id = ? AND id != ? AND po_number_raw = ?
          AND (status = 'Paid' OR action = 'approve')
        LIMIT 1
        """,
        (shop_id, invoice_id, po_raw),
    ).fetchone()
    if dup_po:
        _set_check(checks, "Duplicate Detection", "Failed", "Order is already paid or reserved for approval.")
        return stop("Blocked", "This order is already paid or reserved.", po_id=po_id, label="Payment blocked")

    _set_check(checks, "Duplicate Detection", "Passed", "No duplicate invoice or active PO settlement found.")

    # Mandatory supplier account verification check (never auto-trust uploaded accounts)
    if not po["account_is_trusted"] or po["account_verification_status"] != "verified":
        msg = (
            f"Supplier payment account {po['trusted_account_ref']} is "
            f"{po['account_verification_status'].replace('_', ' ')}. "
            "Complete independent verification and owner confirmation before payment."
        )
        _set_check(checks, "Payment Account Verification", "Review Required", msg)
        return stop("Review", msg, po_id=po_id, three_way_status="incomplete")

    # Header-level mismatches (amount & payee)
    flags: list[str] = []
    po_total_paise = int(po["total_paise"])
    trusted_acc_ref = po["trusted_account_ref"]
    if trusted_acc_ref != claimed_acc:
        msg_acc = (
            f"Changed payee. Trusted {trusted_acc_ref}, received {claimed_acc}. "
            "Verify separately and request a corrected bill."
        )
        flags.append(msg_acc)
        _set_check(checks, "Payment Account Verification", "Failed", msg_acc)
    # Mandatory external beneficiary mapping verification for RAZORPAYX_TEST
    provider = _get_shop_provider(con, shop_id)
    if provider == "RAZORPAYX_TEST" and not bool(is_demo):
        rzp_contact = po["razorpay_contact_id"]
        rzp_fa = po["razorpay_fund_account_id"]
        rzp_status = str(po["razorpay_mapping_status"] or "").lower()
        rzp_confirmed = po["razorpay_owner_confirmed_at"]
        if not rzp_contact or not rzp_fa or rzp_status != "verified" or not rzp_confirmed:
            msg_rzp = (
                f"RazorpayX Test Mode beneficiary mapping is not verified for trusted account {trusted_acc_ref}. "
                "Link and owner-confirm an active RazorpayX contact and fund account on the Suppliers page before payout."
            )
            _set_check(checks, "Payment Account Verification", "Review Required", msg_rzp)
            return stop("Review", msg_rzp, po_id=po_id, three_way_status="incomplete")
        _set_check(checks, "Payment Account Verification", "Passed", f"Matched verified trusted account {trusted_acc_ref} and RazorpayX fund account {rzp_fa}.")
    else:
        _set_check(checks, "Payment Account Verification", "Passed", f"Matched verified trusted account {trusted_acc_ref}.")

    if po_total_paise != amount_paise:
        msg_amt = f"Order {_format_inr(po_total_paise)} vs bill {_format_inr(amount_paise)}."
        flags.append(msg_amt)
        _set_check(checks, "Product Price Matching", "Failed", msg_amt)

    if flags:
        return stop("Review", " ".join(flags), po_id=po_id, three_way_status="held")

    # Three-way matching check
    po_item_count = int(
        con.execute("SELECT COUNT(*) FROM order_items WHERE purchase_order_id = ?", (po_id,)).fetchone()[0]
    )
    matching_mode = "legacy_header"
    three_way_status = "header_only"
    three_way_report: dict[str, Any] = {}

    if inv_items:
        matching_mode = "three_way"
        three_way_report = _execute_three_way_match(con, shop_id, inv, po, inv_items)
        three_way_status = three_way_report["status"]
        line_statuses = {ln.get("status") for ln in three_way_report.get("lines", [])}
        if three_way_status == "matched":
            _set_check(checks, "Goods Received Matching", "Passed", f"All {len(inv_items)} product line(s) match accepted delivery quantities.")
            _set_check(checks, "Product Price Matching", "Passed", "All unit prices, line totals, and grand total match the PO.")
        else:
            if line_statuses & {"not_received", "partial_delivery", "qty_exceeded"}:
                _set_check(checks, "Goods Received Matching", "Failed", "Delivery shortage or quantity exceeds accepted goods received.")
            else:
                _set_check(checks, "Goods Received Matching", "Review Required", "Three-way check incomplete or product mismatch detected.")
            if line_statuses & {"price_mismatch", "mismatch"}:
                _set_check(checks, "Product Price Matching", "Failed", "Unit price, product, unit, or line total mismatch detected.")
            else:
                _set_check(checks, "Product Price Matching", "Passed", "Unit prices match where products were matched.")
            msg = " ".join(three_way_report["issues"]) or "Three-way match failed. Payment held for review."
            return stop(
                "Review",
                msg,
                action=None,  # Mandatory safety check: cannot be bypassed by owner approval!
                po_id=po_id,
                matching_mode=matching_mode,
                three_way_status=three_way_status,
                three_way_report=three_way_report,
            )
    elif po_item_count > 1 or is_uploaded_doc or (not bool(po["is_demo"]) and inv["source"] == "api"):
        # Never assume missing invoice items match a multi-product PO or uploaded document!
        matching_mode = "incomplete"
        three_way_status = "incomplete"
        three_way_report = {
            "status": "incomplete",
            "issues": [
                "Missing invoice line items. Three-way matching requires extracted product names, quantities, and unit prices."
            ],
            "can_approve": False,
        }
        _set_check(checks, "Goods Received Matching", "Review Required", "Cannot verify delivery without invoice line items.")
        _set_check(checks, "Product Price Matching", "Review Required", "Cannot verify unit prices without invoice line items.")
        return stop(
            "Review",
            three_way_report["issues"][0],
            action=None,
            po_id=po_id,
            matching_mode=matching_mode,
            three_way_status=three_way_status,
            three_way_report=three_way_report,
        )
    else:
        _set_check(checks, "Goods Received Matching", "Not Evaluated", "Legacy header-only synthetic bill.")
        _set_check(checks, "Product Price Matching", "Passed", f"Header amount matches PO {_format_inr(po_total_paise)}.")

    # Budget & Predictive Cash-Flow Protection using live DB sums (excluding this invoice's own reservation if approving).
    budget = database.compute_budget_summary(con, shop_id)
    own_reserved = int(
        con.execute(
            "SELECT COALESCE(SUM(requested_amount_paise), 0) AS total FROM approvals WHERE invoice_id = ? AND status = 'pending'",
            (invoice_id,),
        ).fetchone()["total"]
    )
    cf = database.compute_cashflow_projection(budget, amount_paise, exclude_reserved_paise=own_reserved)
    available_paise = cf["available_paise"]
    if cf["exceeds_budget"]:
        msg_bud = f"Only {_format_inr(max(0, available_paise))} available including reservations."
        _set_check(checks, "Budget Validation", "Failed", msg_bud)
        return stop(
            "Blocked",
            msg_bud,
            po_id=po_id,
            matching_mode=matching_mode,
            three_way_status=three_way_status,
            three_way_report=three_way_report,
            label="Payment blocked",
        )

    if cf["breaches_reserve"] and cf["reserve_protection_mode"] == "ADVISORY":
        _set_check(checks, "Budget Validation", "Passed", f"{_format_inr(available_paise)} available. Advisory: {cf['messages']['en']}")
        database.log_audit(
            con, shop_id, invoice_id=invoice_id, purchase_order_id=po_id,
            actor_user_id=owner_id, event_type="reserve_warning_advisory", day_label=day_label,
            invoice_number=inv_num, amount_paise=amount_paise, decision="Advisory Warning",
            reason=cf["messages"]["en"], metadata={"projected_shortage_paise": cf["projected_shortage_paise"], "reserve_target_paise": cf["reserve_target_paise"]},
            is_demo=is_demo, created_at=utc_now(),
        )
    else:
        _set_check(checks, "Budget Validation", "Passed", f"{_format_inr(available_paise)} available within weekly limit.")

    threshold_paise = budget["approval_threshold_paise"]
    if cf["requires_approval"] and not approved:
        app_reason_code = cf["approval_reason"]
        if app_reason_code == "both":
            reason = (
                f"Above {_format_inr(threshold_paise)} AND {cf['messages']['en']} "
                "Budget reserved pending owner approval with reserve shortage acknowledgement."
            )
        elif app_reason_code == "reserve_protection":
            reason = f"Reserve Protection: {cf['messages']['en']} Budget reserved pending owner approval."
        else:
            reason = f"Above {_format_inr(threshold_paise)}. Budget reserved pending owner approval."
        _set_check(checks, "Approval Requirement", "Review Required", reason)
        now = utc_now()
        con.execute(
            """
            INSERT OR IGNORE INTO approvals
                (shop_id, invoice_id, requested_amount_paise, status, reason, approval_reason, reserve_shortage_paise, requested_at, is_demo, created_at, updated_at)
            VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)
            """,
            (shop_id, invoice_id, amount_paise, reason, app_reason_code, cf["projected_shortage_paise"], now, is_demo, now, now),
        )
        con.execute(
            "UPDATE purchase_orders SET status = 'reserved', updated_at = ? WHERE id = ? AND status = 'open'",
            (now, po_id),
        )
        return stop(
            "Review",
            reason,
            action="approve",
            po_id=po_id,
            matching_mode=matching_mode,
            three_way_status=three_way_status,
            three_way_report=three_way_report,
            label="Owner approval required",
        )

    _set_check(
        checks,
        "Approval Requirement",
        "Passed",
        "Owner approval granted." if approved else f"Within auto-pay limit ({_format_inr(threshold_paise)}).",
    )
    payment_id, dispatch_provider = _execute_payout(
        con, shop_id, owner_id, inv, po,
        approved=approved,
        matching_mode=matching_mode,
        three_way_status=three_way_status,
        three_way_report=three_way_report,
        event_type=event_type,
    )
    con.execute(
        "UPDATE invoices SET checks_json = ?, final_decision_label = ? WHERE id = ?",
        (
            json.dumps(list(checks.values())),
            "Payment processing" if dispatch_provider else "Payment completed",
            invoice_id,
        ),
    )
    updated = con.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    serialized = _serialize_invoice_row(updated)
    if dispatch_provider:
        serialized["_pending_dispatch_payment_id"] = payment_id
        serialized["_pending_dispatch_provider"] = dispatch_provider
    return serialized


def _create_and_decide_invoice(
    con: sqlite3.Connection,
    shop_id: int,
    owner_id: int,
    raw_text: str,
    day_label: str,
    *,
    source: str = "manual",
    is_demo: int = 1,
    items: list[dict[str, Any]] | None = None,
    metadata_updates: dict[str, Any] | None = None,
    document_id: int | None = None,
) -> dict[str, Any]:
    parsed = parse(raw_text)
    inv_num = norm(parsed.get("id") or "")
    sup_raw = norm(parsed.get("supplier") or "")
    po_raw = norm(parsed.get("po") or "")
    acc_raw = norm(parsed.get("account") or "")
    amount_paise = rupees_to_paise(parsed.get("amount") or 0)
    now = utc_now()

    cur = con.execute(
        """
        INSERT INTO invoices (
            shop_id, supplier_id, purchase_order_id,
            invoice_number, canonical_invoice_number,
            supplier_name_raw, po_number_raw, claimed_account_ref,
            amount_paise, day_label, status, reason, action,
            raw_text, errors_json, suggestions_json,
            matching_mode, three_way_status, three_way_report_json, is_legacy_incomplete,
            source, is_demo, created_at, updated_at
        ) VALUES (?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, 'Review', 'Pending evaluation.', NULL, ?, ?, ?, ?, 'not_evaluated', '{}', ?, ?, ?, ?, ?)
        """,
        (
            shop_id, inv_num, canonical_inv(inv_num), sup_raw, po_raw, acc_raw,
            amount_paise, day_label, raw_text,
            json.dumps(parsed.get("errors") or []),
            json.dumps(parsed.get("suggestions") or []),
            "three_way" if items else "legacy_header",
            0 if items else 1,
            source, 1 if is_demo else 0, now, now,
        ),
    )
    invoice_id = int(cur.lastrowid)

    if items:
        for idx, item in enumerate(items, start=1):
            qty = quantize_qty(item["quantity"])
            unit_price_paise = int(item["unit_price_paise"])
            line_total_paise = (
                int(item["line_total_paise"])
                if item.get("line_total_paise") is not None
                else calc_line_total_paise(qty, unit_price_paise)
            )
            con.execute(
                """
                INSERT INTO invoice_items (
                    invoice_id, order_item_id, line_no, item_name, normalized_item_name,
                    description, quantity, unit, unit_price_paise, line_total_paise,
                    match_status, is_demo, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unmatched', ?, ?)
                """,
                (
                    invoice_id,
                    item.get("order_item_id"),
                    int(item.get("line_no") or idx),
                    str(item["item_name"]).strip(),
                    canonical_product(item["item_name"]),
                    item.get("description"),
                    float(qty),
                    str(item.get("unit") or "Piece").strip(),
                    unit_price_paise,
                    line_total_paise,
                    1 if is_demo else 0,
                    now,
                ),
            )

    if document_id is not None:
        doc = con.execute("SELECT id FROM invoice_documents WHERE id = ? AND shop_id = ?", (document_id, shop_id)).fetchone()
        require(doc is not None, "Referenced document not found.", 404)
        con.execute("UPDATE invoice_documents SET invoice_id = ? WHERE id = ?", (invoice_id, document_id))
        con.execute("UPDATE invoices SET document_id = ? WHERE id = ?", (document_id, invoice_id))
    if metadata_updates:
        cols = [f"{col} = ?" for col in metadata_updates.keys()]
        vals = list(metadata_updates.values()) + [invoice_id]
        con.execute(f"UPDATE invoices SET {', '.join(cols)} WHERE id = ?", vals)

    return _decide_invoice(con, shop_id, owner_id, invoice_id, approved=False)


def _reject_invoice(
    con: sqlite3.Connection,
    shop_id: int,
    owner_id: int,
    invoice_id: int,
    note: str | None = None,
) -> dict[str, Any]:
    inv = con.execute("SELECT * FROM invoices WHERE id = ? AND shop_id = ?", (invoice_id, shop_id)).fetchone()
    require(inv is not None, "Invoice not found.", 404)
    require(inv["status"] == "Review", "Only invoices awaiting review can be rejected.", 409)
    active_pay = con.execute(
        "SELECT id, status FROM payments WHERE (invoice_id = ? OR (purchase_order_id = ? AND ? IS NOT NULL)) AND status IN ('processing', 'succeeded', 'simulated_paid') LIMIT 1",
        (invoice_id, inv["purchase_order_id"], inv["purchase_order_id"]),
    ).fetchone()
    require(
        active_pay is None,
        f"Cannot reject invoice while a payment is {active_pay['status']} (payment #{active_pay['id']})." if active_pay else "",
        409,
    )
    now = utc_now()
    reason = f"Owner rejected. {inv['reason']}" + (f" Note: {note.strip()}" if note and note.strip() else "")
    con.execute(
        """
        UPDATE approvals
        SET status = 'rejected', decided_by = ?, decided_at = ?, decision_note = ?, updated_at = ?
        WHERE invoice_id = ? AND status = 'pending'
        """,
        (owner_id, now, note.strip() if note else "Owner rejected.", now, invoice_id),
    )
    if inv["purchase_order_id"] is not None:
        con.execute(
            """
            UPDATE purchase_orders
            SET status = 'open', updated_at = ?
            WHERE id = ? AND status = 'reserved'
              AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.purchase_order_id = purchase_orders.id AND p.status IN ('simulated_paid', 'succeeded', 'processing'))
            """,
            (now, int(inv["purchase_order_id"])),
        )
    _record_decision(
        con, shop_id, owner_id, invoice_id,
        day_label=inv["day_label"], invoice_number=inv["invoice_number"],
        amount_paise=int(inv["amount_paise"]), status="Rejected", reason=reason,
        action=None, purchase_order_id=inv["purchase_order_id"], is_demo=int(inv["is_demo"]),
    )
    updated = con.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    return _serialize_invoice_row(updated)


def _reset_demo_data(con: sqlite3.Connection, shop_id: int, owner_id: int) -> dict[str, int]:
    """Reset ONLY synthetic demo transactional records; preserve user data (is_demo=0)."""
    del_pay = con.execute("DELETE FROM payments WHERE shop_id = ? AND is_demo = 1", (shop_id,)).rowcount
    del_app = con.execute("DELETE FROM approvals WHERE shop_id = ? AND is_demo = 1", (shop_id,)).rowcount
    del_inv = con.execute("DELETE FROM invoices WHERE shop_id = ? AND is_demo = 1", (shop_id,)).rowcount
    del_log = con.execute("DELETE FROM audit_logs WHERE shop_id = ? AND is_demo = 1", (shop_id,)).rowcount

    now = utc_now()
    con.execute(
        """
        UPDATE purchase_orders
        SET status = CASE
            WHEN EXISTS (SELECT 1 FROM payments p WHERE p.purchase_order_id = purchase_orders.id AND p.status = 'simulated_paid') THEN 'paid'
            WHEN EXISTS (SELECT 1 FROM approvals a JOIN invoices i ON i.id = a.invoice_id WHERE i.purchase_order_id = purchase_orders.id AND a.status = 'pending') THEN 'reserved'
            ELSE 'open'
        END,
        updated_at = ?
        WHERE shop_id = ? AND status != 'cancelled'
        """,
        (now, shop_id),
    )
    con.execute(
        "UPDATE app_state SET baseline_json = NULL, version = ?, updated_at = ? WHERE shop_id = ?",
        (uuid.uuid4().hex, now, shop_id),
    )
    preserved_user_invoices = int(
        con.execute("SELECT COUNT(*) FROM invoices WHERE shop_id = ? AND is_demo = 0", (shop_id,)).fetchone()[0]
    )
    database.log_audit(
        con, shop_id, event_type="demo_reset", decision="Reset",
        reason=f"Cleared demo records ({del_inv} invoices, {del_pay} payments, {del_app} approvals, {del_log} logs). Preserved {preserved_user_invoices} user invoices.",
        actor_user_id=owner_id, is_demo=1,
        metadata={
            "deleted_invoices": del_inv, "deleted_payments": del_pay,
            "deleted_approvals": del_app, "deleted_logs": del_log,
            "preserved_user_invoices": preserved_user_invoices,
        },
        created_at=now,
    )
    return {
        "deleted_invoices": del_inv, "deleted_payments": del_pay,
        "deleted_approvals": del_app, "deleted_logs": del_log,
        "preserved_user_invoices": preserved_user_invoices,
    }


def _desk_action(con: sqlite3.Connection, shop_id: int, owner_id: int, d: dict[str, Any]) -> None:
    op = d.get("op")
    if op == "reset":
        _reset_demo_data(con, shop_id, owner_id)
        return
    if op == "week":
        count_existing = int(con.execute("SELECT COUNT(*) FROM invoices WHERE shop_id = ?", (shop_id,)).fetchone()[0])
        require(count_existing == 0, "Invoices already exist. Reset demo data before running the sample week.")
        for raw, day in zip(week, "Mon Mon Tue Wed Thu Fri Sat Sun".split()):
            _create_and_decide_invoice(con, shop_id, owner_id, raw, day, source="sample_week", is_demo=1)
    elif op == "submit":
        raw = d.get("raw")
        require(isinstance(raw, str) and 0 < len(raw) <= 4096, "Provide invoice text up to 4,096 characters.")
        _create_and_decide_invoice(con, shop_id, owner_id, raw, "Manual", source="manual", is_demo=1)
    elif op in ("approve", "reject"):
        i = d.get("i")
        require(type(i) is int and i >= 0, "Invalid invoice index.")
        inv_rows = con.execute("SELECT * FROM invoices WHERE shop_id = ? ORDER BY id ASC", (shop_id,)).fetchall()
        require(0 <= i < len(inv_rows), "Invoice index out of range.")
        inv = inv_rows[i]
        require(inv["status"] == "Review", "Only review invoices can be decided.")
        if op == "approve":
            require(inv["action"] == "approve", "This invoice is held by safety checks and cannot be approved until resolved.")
            _decide_invoice(con, shop_id, owner_id, int(inv["id"]), approved=True)
        else:
            _reject_invoice(con, shop_id, owner_id, int(inv["id"]))
    elif op == "baseline":
        answers = d.get("answers")
        require(
            isinstance(answers, list) and len(answers) == 8
            and all(x in ["Pay", "Block", "Review", "Approve"] for x in answers),
            "Provide all 8 baseline decisions.",
        )
        baseline = {
            "answers": answers,
            "score": sum(x == y for x, y in zip(answers, "Pay Pay Block Review Review Approve Pay Block".split())),
            "caught": sum(answers[idx] in ["Review", "Block"] for idx in (2, 4)),
        }
        con.execute(
            "UPDATE app_state SET baseline_json = ?, updated_at = ? WHERE shop_id = ?",
            (json.dumps(baseline), utc_now(), shop_id),
        )
    else:
        require(False, "Unsupported operation.")
    _rotate_version(con, shop_id)


# ---------------------------------------------------------------------------
# Existing routes (preserved for frontend & test compatibility)
# ---------------------------------------------------------------------------

@app.get("/")
def index():
    return FileResponse(root / "index.html")


@app.post("/read")
def read(file: UploadFile, remote: bool = False):
    data = file.file.read(4000001)
    if not 0 < len(data) <= 4000000:
        raise HTTPException(422, "Choose a non-empty file up to 4 MB.")
    try:
        raw, method = extract(data, remote)
        return dict(raw=raw[:4096], method=method, parsed=parse(raw[:4096]))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(422, "Extraction failed. Check file, OCR language or model access. Paste text to continue.")


@app.post("/desk")
def desk(d: dict[str, Any]):
    ensure_db()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        op = d.get("op", "get")
        if op != "get":
            app_state = con.execute("SELECT version FROM app_state WHERE shop_id = ?", (shop_id,)).fetchone()
            require(app_state is not None and d.get("version") == app_state["version"])
            _desk_action(con, shop_id, owner_id, d)
        state = _build_desk_state(con, shop_id)
        orders = _fetch_orders(con, shop_id, include_demo=True)
        return dict(
            state=state,
            orders=orders,
            week=week,
            cloud=bool(os.getenv("GEMINI_API_KEY")),
            ocr=bool(ocr),
        )


# ---------------------------------------------------------------------------
# Pydantic request schemas
# ---------------------------------------------------------------------------

class SupplierCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    account_ref: str | None = Field(default=None, max_length=64)
    account_label: str | None = Field(default="Primary synthetic account", max_length=120)
    bank_name: str | None = Field(default=None, max_length=120)
    ifsc: str | None = Field(default=None, max_length=20)
    upi_id: str | None = Field(default=None, max_length=120)
    contact_name: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=120)
    address: str | None = Field(default=None, max_length=300)
    gstin: str | None = Field(default=None, max_length=32)
    notes: str | None = Field(default=None, max_length=500)
    is_demo: bool = False

    @field_validator("name")
    @classmethod
    def clean_name(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 2:
            raise ValueError("Business name is too short.")
        return v

    @field_validator("phone")
    @classmethod
    def check_phone(cls, v: str | None) -> str | None:
        return _validate_phone(v)

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str | None) -> str | None:
        return _validate_email(v)


class SupplierUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    contact_name: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=120)
    address: str | None = Field(default=None, max_length=300)
    gstin: str | None = Field(default=None, max_length=32)
    status: Literal["active", "inactive", "suspended"] | None = None
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("phone")
    @classmethod
    def check_phone(cls, v: str | None) -> str | None:
        return _validate_phone(v)

    @field_validator("email")
    @classmethod
    def check_email(cls, v: str | None) -> str | None:
        return _validate_email(v)


class SupplierAccountCreate(BaseModel):
    account_ref: str = Field(min_length=2, max_length=64)
    account_label: str | None = Field(default=None, max_length=120)
    bank_name: str | None = Field(default=None, max_length=120)
    ifsc: str | None = Field(default=None, max_length=20)
    upi_id: str | None = Field(default=None, max_length=120)
    is_demo: bool = False


class SupplierAccountUpdate(BaseModel):
    account_label: str | None = Field(default=None, max_length=120)
    bank_name: str | None = Field(default=None, max_length=120)
    ifsc: str | None = Field(default=None, max_length=20)
    upi_id: str | None = Field(default=None, max_length=120)


class IndependentVerifyRequest(BaseModel):
    check_ref: str | None = Field(default=None, max_length=64)
    note: str = Field(default="Simulated out-of-band phone callback verification passed.", max_length=300)


class OwnerConfirmRequest(BaseModel):
    confirmed: bool = True
    make_primary: bool = True
    note: str = Field(default="Owner confirmed verified synthetic payment account.", max_length=300)


class OrderItemCreate(BaseModel):
    line_no: int | None = Field(default=None, gt=0)
    item_name: str = Field(min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=300)
    sku: str | None = Field(default=None, max_length=64)
    quantity: float = Field(gt=0)
    unit: str = Field(default="Piece", min_length=1, max_length=32)
    unit_price_paise: int = Field(ge=0)
    line_total_paise: int | None = Field(default=None, ge=0)
    sync_total: bool = False
    is_demo: bool = False


class OrderItemUpdate(BaseModel):
    item_name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=300)
    sku: str | None = Field(default=None, max_length=64)
    quantity: float | None = Field(default=None, gt=0)
    unit: str | None = Field(default=None, min_length=1, max_length=32)
    unit_price_paise: int | None = Field(default=None, ge=0)
    line_total_paise: int | None = Field(default=None, ge=0)
    sync_total: bool = False


class PurchaseOrderCreate(BaseModel):
    po_number: str | None = Field(default=None, max_length=40)
    supplier_id: int = Field(gt=0)
    trusted_account_id: int | None = Field(default=None, gt=0)
    total_paise: int | None = Field(default=None, gt=0)
    order_date: str | None = Field(default=None, max_length=20)
    expected_date: str | None = Field(default=None, max_length=20)
    notes: str | None = Field(default=None, max_length=500)
    items: list[OrderItemCreate] = Field(default_factory=list)
    is_demo: bool = False


class PurchaseOrderUpdate(BaseModel):
    total_paise: int | None = Field(default=None, gt=0)
    trusted_account_id: int | None = Field(default=None, gt=0)
    status: Literal["open", "cancelled"] | None = None
    expected_date: str | None = Field(default=None, max_length=20)
    notes: str | None = Field(default=None, max_length=500)


class GoodsReceivedItemInput(BaseModel):
    order_item_id: int = Field(gt=0)
    received_qty: float = Field(ge=0)
    damaged_qty: float = Field(default=0, ge=0)
    notes: str | None = Field(default=None, max_length=300)


class GoodsReceivedCreate(BaseModel):
    purchase_order_id: int = Field(gt=0)
    order_item_id: int | None = Field(default=None, gt=0)
    grn_number: str | None = Field(default=None, max_length=40)
    received_qty: float | None = Field(default=None, ge=0)
    condition: Literal["accepted", "partial", "damaged", "rejected"] = "accepted"
    delivery_date: str | None = Field(default=None, max_length=20)
    received_at: str | None = Field(default=None, max_length=40)
    notes: str | None = Field(default=None, max_length=500)
    items: list[GoodsReceivedItemInput] = Field(default_factory=list)
    is_demo: bool = False


class GoodsReceivedUpdate(BaseModel):
    received_qty: float | None = Field(default=None, ge=0)
    condition: Literal["accepted", "partial", "damaged", "rejected"] | None = None
    notes: str | None = Field(default=None, max_length=500)


class InvoiceItemCreate(BaseModel):
    order_item_id: int | None = Field(default=None, gt=0)
    line_no: int | None = Field(default=None, gt=0)
    item_name: str = Field(min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=300)
    quantity: float = Field(gt=0)
    unit: str = Field(default="Piece", min_length=1, max_length=32)
    unit_price_paise: int = Field(ge=0)
    line_total_paise: int | None = Field(default=None, ge=0)


class InvoiceCreate(BaseModel):
    raw: str | None = Field(default=None, max_length=4096)
    invoice_number: str | None = Field(default=None, max_length=40)
    supplier: str | None = Field(default=None, max_length=120)
    po_number: str | None = Field(default=None, max_length=40)
    invoice_date: str | None = Field(default=None, max_length=32)
    currency: str = Field(default="INR", max_length=8)
    amount_paise: int | None = Field(default=None, ge=0)
    subtotal_paise: int | None = Field(default=None, ge=0)
    tax_paise: int | None = Field(default=None, ge=0)
    discount_paise: int | None = Field(default=None, ge=0)
    account_ref: str | None = Field(default=None, max_length=64)
    day_label: str = Field(default="API", max_length=20)
    document_id: int | None = Field(default=None, gt=0)
    extraction_method: str | None = Field(default=None, max_length=80)
    extracted_json: dict[str, Any] | None = None
    calculated_json: dict[str, Any] | None = None
    uncertain_fields: list[str] = Field(default_factory=list)
    items: list[InvoiceItemCreate] = Field(default_factory=list)
    is_demo: bool = False


class InvoiceCorrectionField(BaseModel):
    field_name: str = Field(min_length=1, max_length=64)
    new_value: str | None = Field(default=None, max_length=300)
    reason: str = Field(min_length=3, max_length=300)


class InvoiceCorrectionRequest(BaseModel):
    corrections: list[InvoiceCorrectionField] = Field(min_length=1)


class InvoiceUpdate(BaseModel):
    day_label: str | None = Field(default=None, max_length=20)
    reason: str | None = Field(default=None, max_length=500)


class BudgetUpdate(BaseModel):
    limit_paise: int = Field(ge=0)
    approval_threshold_paise: int | None = Field(default=None, ge=0)
    reserve_target_paise: int | None = Field(default=None, ge=0)
    reserve_protection_mode: Literal["ADVISORY", "PROTECTED"] | None = None
    period_start: str | None = Field(default=None, max_length=20)
    period_end: str | None = Field(default=None, max_length=20)


class ApprovalCreate(BaseModel):
    invoice_id: int = Field(gt=0)
    reason: str = Field(default="Owner approval requested.", min_length=3, max_length=300)
    is_demo: bool = False


class ApprovalDecision(BaseModel):
    decision: Literal["approve", "reject"]
    note: str | None = Field(default=None, max_length=300)
    acknowledge_reserve_override: bool = False


def _handle_integrity(exc: sqlite3.IntegrityError, msg: str = "Database constraint violation or duplicate record.") -> None:
    raise HTTPException(409, msg) from exc


# ---------------------------------------------------------------------------
# Meta & Overview
# ---------------------------------------------------------------------------

@app.get("/api/meta")
def api_meta():
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        return {
            "unit_options": UNIT_OPTIONS,
            "next_supplier_code": database.next_supplier_code(con),
            "next_po_number": database.next_po_number(con, shop_id),
            "next_grn_number": database.next_grn_number(con, shop_id),
            "today": today_iso(),
            "gemini_configured": gemini_configured(),
            "gemini_sdk_installed": gemini_sdk_installed(),
            "gemini_model": os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL,
            "ocr_available": bool(ocr),
            "payment_provider": _get_shop_provider(con, shop_id),
            "razorpay_test_configured": razorpay_service.is_test_mode_configured(),
            "razorpay_account_configured": bool(razorpay_service.get_configured_account_number()),
            "db_backend": "postgresql" if database._is_postgres_target(db) else "sqlite",
            "cloud_payouts_disabled": _external_payouts_disabled(),
            "cloud_uploads_disabled": _cloud_uploads_disabled(),
        }


class PaymentProviderUpdate(BaseModel):
    provider: Literal["LOCAL_SIMULATION", "RAZORPAYX_TEST"]


class LinkRazorpayRequest(BaseModel):
    contact_id: str = Field(min_length=5, max_length=64)
    fund_account_id: str = Field(min_length=5, max_length=64)
    owner_confirmed: bool = False


@app.get("/api/settings/payment-provider")
def get_payment_provider():
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        rzp_ok = razorpay_service.is_test_mode_configured()
        rzp_acct = bool(razorpay_service.get_configured_account_number())
        return {
            "provider": _get_shop_provider(con, shop_id),
            "allowed_providers": ["LOCAL_SIMULATION", "RAZORPAYX_TEST"],
            "razorpay_test_configured": rzp_ok,
            "razorpay_account_configured": rzp_acct,
            "environment": "TEST_MODE" if (rzp_ok and rzp_acct) else "LOCAL",
        }


@app.put("/api/settings/payment-provider")
def update_payment_provider(payload: PaymentProviderUpdate):
    ensure_db()
    if payload.provider == "RAZORPAYX_TEST":
        if _external_payouts_disabled():
            raise HTTPException(
                403,
                "External payouts are disabled in cloud deployments until secure authentication is implemented. Use LOCAL_SIMULATION.",
            )
        if not razorpay_service.is_test_mode_configured():
            raise HTTPException(
                400,
                "RazorpayX Test Mode credentials are missing or do not begin with 'rzp_test_'.",
            )
        if not razorpay_service.get_configured_account_number():
            raise HTTPException(
                400,
                "RAZORPAYX_ACCOUNT_NUMBER is not set in .env.",
            )
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        con.execute(
            "UPDATE shops SET payment_provider = ?, updated_at = ? WHERE id = ?",
            (payload.provider, now, shop_id),
        )
        database.log_audit(
            con, shop_id, actor_user_id=owner_id,
            event_type="payment_provider_changed", decision=payload.provider,
            reason=f"Owner switched active payment provider to {payload.provider}. Live mode is disabled.",
            is_demo=0, created_at=now,
        )
        _rotate_version(con, shop_id)
        return {
            "provider": payload.provider,
            "razorpay_test_configured": razorpay_service.is_test_mode_configured(),
            "razorpay_account_configured": bool(razorpay_service.get_configured_account_number()),
        }


@app.post("/api/settings/razorpayx/test-connection")
def test_razorpayx_connection():
    """Read-only Test Mode credential check (never initiates a payout)."""
    try:
        res = razorpay_service.validate_test_credentials()
        acct_ok = bool(razorpay_service.get_configured_account_number())
        return {
            "ok": True,
            "mode": "TEST",
            "http_status": res["http_status"],
            "account_number_configured": acct_ok,
        }
    except razorpay_service.RazorpayError as exc:
        raise HTTPException(422, exc.message) from exc


@app.post("/api/suppliers/{supplier_id}/accounts/{account_id}/link-razorpay")
def link_razorpay_beneficiary(supplier_id: int, account_id: int, payload: LinkRazorpayRequest):
    """Verify and explicitly owner-confirm linking a RazorpayX contact + fund account to a trusted supplier account."""
    require(payload.owner_confirmed, "Explicit owner confirmation is required to link a RazorpayX account.", 400)
    ensure_db()
    contact_id = payload.contact_id.strip()
    fund_account_id = payload.fund_account_id.strip()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        sup = con.execute("SELECT * FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id)).fetchone()
        require(sup is not None, "Supplier not found.", 404)
        acc = con.execute("SELECT * FROM supplier_accounts WHERE id = ? AND supplier_id = ?", (account_id, supplier_id)).fetchone()
        require(acc is not None, "Supplier account not found.", 404)
        require(acc["is_trusted"] and acc["verification_status"] == "verified", "Complete supplier account verification before linking RazorpayX.", 409)

    try:
        ver = razorpay_service.verify_contact_and_fund_account(contact_id, fund_account_id)
    except razorpay_service.RazorpayError as exc:
        code = 409 if exc.status_code == 409 else 422
        raise HTTPException(code, exc.message) from exc

    now = utc_now()
    try:
        with database.transaction(db) as con:
            owner_id, shop_id = database.get_default_context(con)
            con.execute(
                """
                UPDATE supplier_accounts
                SET razorpay_contact_id = ?,
                    razorpay_fund_account_id = ?,
                    razorpay_mapping_status = 'verified',
                    razorpay_verification_status = 'verified',
                    razorpay_verified_at = ?,
                    razorpay_owner_confirmed_at = ?,
                    razorpay_owner_confirmed_by = ?,
                    razorpay_beneficiary_masked = ?,
                    updated_at = ?
                WHERE id = ? AND supplier_id = ?
                """,
                (
                    ver["contact_id"], ver["fund_account_id"], now, now, owner_id,
                    ver["masked_summary"], now, account_id, supplier_id,
                ),
            )
            database.log_audit(
                con, shop_id, actor_user_id=owner_id,
                event_type="razorpay_mapping_verified", decision="VERIFIED",
                reason=f"Owner verified & linked RazorpayX contact {ver['contact_id']} / fund account {ver['fund_account_id']} ({ver['masked_summary']}) to {sup['name']}.",
                is_demo=0, metadata={"supplier_id": supplier_id, "account_id": account_id, "fund_account_id": ver["fund_account_id"]},
                created_at=now,
            )
            updated = dict(con.execute("SELECT * FROM supplier_accounts WHERE id = ?", (account_id,)).fetchone())
            return {"account": updated, "razorpay": ver}
    except database.INTEGRITY_ERRORS as exc:
        _handle_integrity(exc, f"Fund account {fund_account_id} is already linked to another supplier account.")


@app.post("/api/suppliers/{supplier_id}/accounts/{account_id}/unlink-razorpay")
def unlink_razorpay_beneficiary(supplier_id: int, account_id: int):
    ensure_db()
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        sup = con.execute("SELECT id, name FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id)).fetchone()
        require(sup is not None, "Supplier not found.", 404)
        acc = con.execute("SELECT * FROM supplier_accounts WHERE id = ? AND supplier_id = ?", (account_id, supplier_id)).fetchone()
        require(acc is not None, "Supplier account not found.", 404)
        con.execute(
            """
            UPDATE supplier_accounts
            SET razorpay_contact_id = NULL,
                razorpay_fund_account_id = NULL,
                razorpay_mapping_status = 'unlinked',
                razorpay_verification_status = 'unverified',
                razorpay_verified_at = NULL,
                razorpay_owner_confirmed_at = NULL,
                razorpay_owner_confirmed_by = NULL,
                razorpay_beneficiary_masked = NULL,
                updated_at = ?
            WHERE id = ?
            """,
            (now, account_id),
        )
        database.log_audit(
            con, shop_id, actor_user_id=owner_id,
            event_type="razorpay_mapping_unlinked", decision="Unlinked",
            reason=f"Unlinked RazorpayX mapping from account {acc['account_ref']} ({sup['name']}).",
            is_demo=0, metadata={"supplier_id": supplier_id, "account_id": account_id}, created_at=now,
        )
        return {"account": dict(con.execute("SELECT * FROM supplier_accounts WHERE id = ?", (account_id,)).fetchone())}


@app.post("/api/payments/{payment_id}/reconcile")
def reconcile_payment_endpoint(payment_id: int):
    """Refresh payout status from RazorpayX Test Mode."""
    ensure_db()
    with database.connection(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        pay = con.execute("SELECT * FROM payments WHERE id = ? AND shop_id = ?", (payment_id, shop_id)).fetchone()
        require(pay is not None, "Payment not found.", 404)
        provider = str(pay["provider"])
        if provider == "LOCAL_SIMULATION":
            return {"payment": dict(pay), "message": "Local simulation payments do not require provider reconciliation."}
        rp_pid = str(pay["razorpay_payout_id"]) if pay["razorpay_payout_id"] else None

    if provider == "RAZORPAYX_TEST":
        if not rp_pid:
            raise HTTPException(
                409,
                "No RazorpayX payout_id is recorded yet for this ambiguous attempt. Check the RazorpayX Test Dashboard before retrying.",
            )
        try:
            rec = razorpay_service.reconcile_payout(rp_pid)
        except razorpay_service.RazorpayError as exc:
            raise HTTPException(502 if (exc.status_code == 0 or exc.status_code >= 500) else 422, exc.message) from exc
        with database.transaction(db) as con:
            updated = _apply_razorpay_reconciliation_result(con, payment_id, rec, actor_user_id=owner_id)
            _rotate_version(con, shop_id)
            return {"payment": updated, "reconciliation": rec}

    raise HTTPException(
        409,
        f"Provider {provider} adapter is no longer enabled. Reconcile this historical record manually.",
    )


@app.get("/api/payments/{payment_id}/receipt.pdf")
def download_payment_receipt(payment_id: int):
    """Download a PDF receipt with SANDBOX TEST PAYMENT watermark for confirmed payouts only."""
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        row = con.execute(
            """
            SELECT p.*, po.po_number, s.name AS supplier_name, s.supplier_code,
                   sh.name AS shop_name, i.invoice_number, i.checks_json
            FROM payments p
            JOIN purchase_orders po ON po.id = p.purchase_order_id
            JOIN suppliers s ON s.id = p.supplier_id
            JOIN shops sh ON sh.id = p.shop_id
            JOIN invoices i ON i.id = p.invoice_id
            WHERE p.id = ? AND p.shop_id = ?
            """,
            (payment_id, shop_id),
        ).fetchone()
        require(row is not None, "Payment not found.", 404)
        require(
            row["status"] in ("succeeded", "simulated_paid"),
            "Receipts are only available for confirmed successful payouts (not processing, failed, or reversed).",
            409,
        )
        items_rows = con.execute(
            "SELECT item_name, quantity, unit, unit_price_paise, line_total_paise FROM invoice_items WHERE invoice_id = ? ORDER BY line_no ASC, id ASC",
            (int(row["invoice_id"]),),
        ).fetchall()
        snap = json.loads(row["beneficiary_snapshot_json"] or "{}") if row["beneficiary_snapshot_json"] else {}
        persisted_checks = json.loads(row["checks_json"] or "[]") if row["checks_json"] else []
        status_label = (
            "PROCESSED (RAZORPAYX TEST)" if row["provider"] == "RAZORPAYX_TEST" and row["status"] == "succeeded"
            else "SIMULATED PAID (LOCAL)"
        )
        receipt_data = {
            **dict(row),
            "payment_id": int(row["id"]),
            "shop_name": row["shop_name"],
            "supplier_code": row["supplier_code"] or format_supplier_code(int(row["supplier_id"])),
            "status_label": status_label,
            "beneficiary_display": snap.get("masked_summary") or row["beneficiary_id"] or row["account_ref_snapshot"],
            "items": [dict(it) for it in items_rows],
            "checks": persisted_checks,
        }
        database.log_audit(
            con, shop_id, invoice_id=int(row["invoice_id"]), purchase_order_id=int(row["purchase_order_id"]),
            payment_id=payment_id, event_type="receipt_generated", decision="Generated",
            reason=f"Generated sandbox PDF receipt for {row['payment_ref']}.",
            invoice_number=row["invoice_number"], amount_paise=int(row["amount_paise"]), is_demo=int(row["is_demo"]),
        )
    pdf_bytes = generate_payment_receipt_pdf(receipt_data)
    safe_inv = re.sub(r"[^A-Za-z0-9_-]", "_", str(receipt_data.get("invoice_number") or f"pay-{payment_id}"))
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="VyapaarRakshak_Receipt_{safe_inv}.pdf"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/overview")
def api_overview():
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        shop = dict(con.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone())
        budget = database.compute_budget_summary(con, shop_id)
        counts = {
            t: int(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            for t in (
                "suppliers", "supplier_accounts", "purchase_orders", "order_items",
                "goods_received", "goods_received_items", "invoices", "invoice_items",
                "payments", "budgets", "approvals", "audit_logs",
            )
        }
        return {"shop": shop, "budget": budget, "counts": counts}


# ---------------------------------------------------------------------------
# Suppliers & Explicit Verification Workflow
# ---------------------------------------------------------------------------

@app.get("/api/suppliers")
def list_suppliers(
    include_demo: bool = True,
    status: str | None = None,
    search: str | None = None,
):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        where = ["s.shop_id = ?"]
        params: list[Any] = [shop_id]
        if not include_demo:
            where.append("s.is_demo = 0")
        if status:
            where.append("s.status = ?")
            params.append(status)
        if search and search.strip():
            like = f"%{search.strip()}%"
            where.append("(s.name LIKE ? OR COALESCE(s.supplier_code, '') LIKE ? OR COALESCE(s.contact_name, '') LIKE ? OR COALESCE(s.phone, '') LIKE ?)")
            params.extend([like, like, like, like])
        rows = con.execute(
            f"""
            SELECT s.*,
                   (SELECT sa.account_ref FROM supplier_accounts sa
                    WHERE sa.supplier_id = s.id
                    ORDER BY sa.is_trusted DESC, sa.is_primary DESC, sa.id ASC LIMIT 1) AS primary_account_ref,
                   (SELECT sa.id FROM supplier_accounts sa
                    WHERE sa.supplier_id = s.id
                    ORDER BY sa.is_trusted DESC, sa.is_primary DESC, sa.id ASC LIMIT 1) AS primary_account_id,
                   (SELECT sa.verification_status FROM supplier_accounts sa
                    WHERE sa.supplier_id = s.id
                    ORDER BY sa.is_trusted DESC, sa.is_primary DESC, sa.id ASC LIMIT 1) AS primary_account_verification_status,
                   (SELECT sa.is_trusted FROM supplier_accounts sa
                    WHERE sa.supplier_id = s.id
                    ORDER BY sa.is_trusted DESC, sa.is_primary DESC, sa.id ASC LIMIT 1) AS primary_account_is_trusted,
                   (SELECT COUNT(*) FROM purchase_orders po WHERE po.supplier_id = s.id) AS order_count
            FROM suppliers s
            WHERE {' AND '.join(where)}
            ORDER BY s.id DESC
            """,
            params,
        ).fetchall()
        return {"suppliers": [dict(r) for r in rows]}


@app.get("/api/suppliers/{supplier_id}")
def get_supplier(supplier_id: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        sup = con.execute(
            "SELECT * FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id)
        ).fetchone()
        require(sup is not None, "Supplier not found.", 404)
        accounts = con.execute(
            "SELECT * FROM supplier_accounts WHERE supplier_id = ? ORDER BY is_trusted DESC, is_primary DESC, id ASC",
            (supplier_id,),
        ).fetchall()
        return {"supplier": dict(sup), "accounts": [dict(a) for a in accounts]}


@app.post("/api/suppliers", status_code=201)
def create_supplier(payload: SupplierCreate):
    """Create a new supplier. All new suppliers and accounts start UNVERIFIED."""
    ensure_db()
    now = utc_now()
    nname = norm(payload.name)
    is_demo = 1 if payload.is_demo else 0
    try:
        with database.transaction(db) as con:
            owner_id, shop_id = database.get_default_context(con)
            cur = con.execute(
                """
                INSERT INTO suppliers (
                    shop_id, name, normalized_name, contact_name, phone, email, address, gstin,
                    verification_status, status, is_demo, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unverified', 'active', ?, ?, ?, ?)
                """,
                (
                    shop_id, payload.name, nname,
                    payload.contact_name.strip() if payload.contact_name else None,
                    payload.phone, payload.email,
                    payload.address.strip() if payload.address else None,
                    payload.gstin.strip() if payload.gstin else None,
                    is_demo, payload.notes, now, now,
                ),
            )
            sup_id = int(cur.lastrowid)
            sup_code = format_supplier_code(sup_id)
            con.execute("UPDATE suppliers SET supplier_code = ? WHERE id = ?", (sup_code, sup_id))

            account = None
            if payload.account_ref and payload.account_ref.strip():
                acc_ref = norm(payload.account_ref)
                acc_cur = con.execute(
                    """
                    INSERT INTO supplier_accounts (
                        supplier_id, account_ref, account_label, bank_name, ifsc, upi_id,
                        verification_status, is_trusted, is_primary, verified_at, is_demo, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'unverified', 0, 1, NULL, ?, ?, ?)
                    """,
                    (
                        sup_id, acc_ref, payload.account_label, payload.bank_name,
                        payload.ifsc, payload.upi_id, is_demo, now, now,
                    ),
                )
                account = dict(
                    con.execute("SELECT * FROM supplier_accounts WHERE id = ?", (int(acc_cur.lastrowid),)).fetchone()
                )
            database.log_audit(
                con, shop_id, actor_user_id=owner_id,
                event_type="supplier_created", decision="Unverified",
                reason=(
                    f"Added supplier {sup_code} ({payload.name}) as unverified."
                    + (f" Account {account['account_ref']} awaits independent verification." if account else "")
                ),
                is_demo=is_demo, metadata={"supplier_id": sup_id, "supplier_code": sup_code}, created_at=now,
            )
            sup = dict(con.execute("SELECT * FROM suppliers WHERE id = ?", (sup_id,)).fetchone())
            return {"supplier": sup, "account": account}
    except database.INTEGRITY_ERRORS as exc:
        _handle_integrity(exc, "A supplier with this business name or account reference already exists.")


@app.put("/api/suppliers/{supplier_id}")
def update_supplier(supplier_id: int, payload: SupplierUpdate):
    ensure_db()
    now = utc_now()
    try:
        with database.transaction(db) as con:
            owner_id, shop_id = database.get_default_context(con)
            existing = con.execute(
                "SELECT * FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id)
            ).fetchone()
            require(existing is not None, "Supplier not found.", 404)
            fields = payload.model_dump(exclude_unset=True)
            if not fields:
                return {"supplier": dict(existing)}
            updates: list[str] = ["updated_at = ?"]
            params: list[Any] = [now]
            if "name" in fields and fields["name"] is not None:
                updates.append("name = ?")
                params.append(fields["name"].strip())
                updates.append("normalized_name = ?")
                params.append(norm(fields["name"]))
            for col in ("contact_name", "phone", "email", "address", "gstin", "status", "notes"):
                if col in fields:
                    val = fields[col].strip() if isinstance(fields[col], str) else fields[col]
                    updates.append(f"{col} = ?")
                    params.append(val or None if col != "status" else val)
            params.append(supplier_id)
            con.execute(f"UPDATE suppliers SET {', '.join(updates)} WHERE id = ?", params)
            sup = dict(con.execute("SELECT * FROM suppliers WHERE id = ?", (supplier_id,)).fetchone())
            database.log_audit(
                con, shop_id, actor_user_id=owner_id,
                event_type="supplier_updated", decision="Updated",
                reason=f"Updated supplier {sup['supplier_code']} ({sup['name']}).",
                is_demo=int(sup["is_demo"]),
                metadata={"supplier_id": supplier_id, "fields": sorted(fields.keys())},
                created_at=now,
            )
            return {"supplier": sup}
    except database.INTEGRITY_ERRORS as exc:
        _handle_integrity(exc, "Another supplier already uses that business name.")


@app.delete("/api/suppliers/{supplier_id}")
def delete_supplier(supplier_id: int):
    ensure_db()
    now = utc_now()
    try:
        with database.transaction(db) as con:
            owner_id, shop_id = database.get_default_context(con)
            existing = con.execute(
                "SELECT * FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id)
            ).fetchone()
            require(existing is not None, "Supplier not found.", 404)
            con.execute("DELETE FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id))
            database.log_audit(
                con, shop_id, actor_user_id=owner_id,
                event_type="supplier_deleted", decision="Deleted",
                reason=f"Deleted supplier {existing['name']}.",
                is_demo=int(existing["is_demo"]), metadata={"supplier_id": supplier_id}, created_at=now,
            )
            return {"deleted": True, "id": supplier_id}
    except database.INTEGRITY_ERRORS as exc:
        _handle_integrity(exc, "Cannot delete supplier with existing purchase orders or payments.")


@app.get("/api/suppliers/{supplier_id}/accounts")
def list_supplier_accounts(supplier_id: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        sup = con.execute("SELECT id FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id)).fetchone()
        require(sup is not None, "Supplier not found.", 404)
        rows = con.execute(
            "SELECT * FROM supplier_accounts WHERE supplier_id = ? ORDER BY is_trusted DESC, is_primary DESC, id ASC",
            (supplier_id,),
        ).fetchall()
        return {"accounts": [dict(r) for r in rows]}


@app.post("/api/suppliers/{supplier_id}/accounts", status_code=201)
def create_supplier_account(supplier_id: int, payload: SupplierAccountCreate):
    """Add a new payment account reference. Always starts unverified & untrusted."""
    ensure_db()
    now = utc_now()
    try:
        with database.transaction(db) as con:
            owner_id, shop_id = database.get_default_context(con)
            sup = con.execute("SELECT * FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id)).fetchone()
            require(sup is not None, "Supplier not found.", 404)
            acc_ref = norm(payload.account_ref)
            cur = con.execute(
                """
                INSERT INTO supplier_accounts (
                    supplier_id, account_ref, account_label, bank_name, ifsc, upi_id,
                    verification_status, is_trusted, is_primary, verified_at, is_demo, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'unverified', 0, 0, NULL, ?, ?, ?)
                """,
                (
                    supplier_id, acc_ref, payload.account_label, payload.bank_name,
                    payload.ifsc, payload.upi_id, 1 if payload.is_demo else 0, now, now,
                ),
            )
            acc = dict(con.execute("SELECT * FROM supplier_accounts WHERE id = ?", (int(cur.lastrowid),)).fetchone())
            database.log_audit(
                con, shop_id, actor_user_id=owner_id,
                event_type="supplier_account_created", decision="Unverified",
                reason=f"Added unverified account {acc_ref} for {sup['name']}. Requires independent verification and owner confirmation.",
                is_demo=1 if payload.is_demo else 0,
                metadata={"supplier_id": supplier_id, "account_id": acc["id"]},
                created_at=now,
            )
            return {"account": acc}
    except database.INTEGRITY_ERRORS as exc:
        _handle_integrity(exc, "Account reference already registered for this supplier.")


@app.put("/api/suppliers/{supplier_id}/accounts/{account_id}")
def update_supplier_account(supplier_id: int, account_id: int, payload: SupplierAccountUpdate):
    ensure_db()
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        sup = con.execute("SELECT * FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id)).fetchone()
        require(sup is not None, "Supplier not found.", 404)
        acc = con.execute(
            "SELECT * FROM supplier_accounts WHERE id = ? AND supplier_id = ?", (account_id, supplier_id)
        ).fetchone()
        require(acc is not None, "Supplier account not found.", 404)
        fields = payload.model_dump(exclude_unset=True)
        updates = ["updated_at = ?"]
        params: list[Any] = [now]
        for col in ("account_label", "bank_name", "ifsc", "upi_id"):
            if col in fields:
                updates.append(f"{col} = ?")
                params.append(fields[col])
        # Invalidate RazorpayX mapping whenever bank payment details change until reverified.
        if any(col in fields and str(fields[col] or "") != str(acc[col] or "") for col in ("bank_name", "ifsc", "upi_id")):
            updates.extend([
                "razorpay_contact_id = NULL",
                "razorpay_fund_account_id = NULL",
                "razorpay_mapping_status = 'unlinked'",
                "razorpay_verification_status = 'unverified'",
                "razorpay_verified_at = NULL",
                "razorpay_owner_confirmed_at = NULL",
                "razorpay_owner_confirmed_by = NULL",
                "razorpay_beneficiary_masked = NULL",
            ])
        params.append(account_id)
        con.execute(f"UPDATE supplier_accounts SET {', '.join(updates)} WHERE id = ?", params)
        updated = dict(con.execute("SELECT * FROM supplier_accounts WHERE id = ?", (account_id,)).fetchone())
        database.log_audit(
            con, shop_id, actor_user_id=owner_id,
            event_type="supplier_account_updated", decision="Updated",
            reason=f"Updated account details for {updated['account_ref']} ({sup['name']}).",
            is_demo=int(updated["is_demo"]), metadata={"supplier_id": supplier_id, "account_id": account_id}, created_at=now,
        )
        return {"account": updated}


@app.post("/api/suppliers/{supplier_id}/accounts/{account_id}/verify-independent")
def verify_supplier_account_independent(supplier_id: int, account_id: int, payload: IndependentVerifyRequest):
    """Step 1 of 2: Record simulated independent out-of-band verification. Still requires owner confirmation."""
    ensure_db()
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        sup = con.execute("SELECT * FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id)).fetchone()
        require(sup is not None, "Supplier not found.", 404)
        acc = con.execute(
            "SELECT * FROM supplier_accounts WHERE id = ? AND supplier_id = ?", (account_id, supplier_id)
        ).fetchone()
        require(acc is not None, "Supplier account not found.", 404)
        check_ref = (payload.check_ref or f"SIM-CHK-{uuid.uuid4().hex[:8].upper()}").strip()
        con.execute(
            """
            UPDATE supplier_accounts
            SET verification_status = 'pending_verification',
                independent_check_ref = ?,
                independent_check_note = ?,
                independent_checked_at = ?,
                is_trusted = 0,
                updated_at = ?
            WHERE id = ?
            """,
            (check_ref, payload.note.strip(), now, now, account_id),
        )
        # Update supplier status only if no other verified trusted account exists
        has_verified = con.execute(
            "SELECT 1 FROM supplier_accounts WHERE supplier_id = ? AND is_trusted = 1 AND verification_status = 'verified'",
            (supplier_id,),
        ).fetchone()
        if not has_verified:
            con.execute(
                "UPDATE suppliers SET verification_status = 'pending_verification', updated_at = ? WHERE id = ?",
                (now, supplier_id),
            )
        database.log_audit(
            con, shop_id, actor_user_id=owner_id,
            event_type="supplier_verification_step1", decision="Pending confirmation",
            reason=f"Simulated independent check {check_ref} passed for {acc['account_ref']} ({sup['name']}). Awaiting owner confirmation.",
            is_demo=int(acc["is_demo"]),
            metadata={"supplier_id": supplier_id, "account_id": account_id, "check_ref": check_ref},
            created_at=now,
        )
        updated = dict(con.execute("SELECT * FROM supplier_accounts WHERE id = ?", (account_id,)).fetchone())
        return {"account": updated}


@app.post("/api/suppliers/{supplier_id}/accounts/{account_id}/confirm-owner")
def confirm_supplier_account_owner(supplier_id: int, account_id: int, payload: OwnerConfirmRequest):
    """Step 2 of 2: Explicit owner confirmation marks an independently verified account as trusted."""
    require(payload.confirmed, "Explicit owner confirmation is required.", 400)
    ensure_db()
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        sup = con.execute("SELECT * FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id)).fetchone()
        require(sup is not None, "Supplier not found.", 404)
        acc = con.execute(
            "SELECT * FROM supplier_accounts WHERE id = ? AND supplier_id = ?", (account_id, supplier_id)
        ).fetchone()
        require(acc is not None, "Supplier account not found.", 404)
        require(
            acc["verification_status"] == "pending_verification",
            "Complete simulated independent verification before owner confirmation.",
            409,
        )
        if payload.make_primary:
            con.execute(
                "UPDATE supplier_accounts SET is_primary = 0, updated_at = ? WHERE supplier_id = ? AND id != ? AND is_primary = 1 AND is_trusted = 1",
                (now, supplier_id, account_id),
            )
        con.execute(
            """
            UPDATE supplier_accounts
            SET verification_status = 'verified',
                is_trusted = 1,
                is_primary = CASE WHEN ? THEN 1 ELSE is_primary END,
                owner_confirmed_by = ?,
                owner_confirmed_at = ?,
                owner_confirmation_note = ?,
                verified_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (1 if payload.make_primary else 0, owner_id, now, payload.note.strip(), now, now, account_id),
        )
        con.execute(
            "UPDATE suppliers SET verification_status = 'verified', updated_at = ? WHERE id = ?",
            (now, supplier_id),
        )
        database.log_audit(
            con, shop_id, actor_user_id=owner_id,
            event_type="supplier_account_verified", decision="Verified",
            reason=f"Owner confirmed trusted payment account {acc['account_ref']} for {sup['name']} (check {acc['independent_check_ref']}).",
            is_demo=int(acc["is_demo"]),
            metadata={"supplier_id": supplier_id, "account_id": account_id},
            created_at=now,
        )
        updated = dict(con.execute("SELECT * FROM supplier_accounts WHERE id = ?", (account_id,)).fetchone())
        return {"account": updated}


@app.post("/api/suppliers/{supplier_id}/accounts/{account_id}/reject-verification")
def reject_supplier_account_verification(supplier_id: int, account_id: int, payload: OwnerConfirmRequest):
    ensure_db()
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        sup = con.execute("SELECT * FROM suppliers WHERE id = ? AND shop_id = ?", (supplier_id, shop_id)).fetchone()
        require(sup is not None, "Supplier not found.", 404)
        acc = con.execute(
            "SELECT * FROM supplier_accounts WHERE id = ? AND supplier_id = ?", (account_id, supplier_id)
        ).fetchone()
        require(acc is not None, "Supplier account not found.", 404)
        con.execute(
            """
            UPDATE supplier_accounts
            SET verification_status = 'rejected', is_trusted = 0,
                razorpay_contact_id = NULL, razorpay_fund_account_id = NULL,
                razorpay_mapping_status = 'unlinked', razorpay_verification_status = 'unverified',
                razorpay_verified_at = NULL, razorpay_owner_confirmed_at = NULL,
                razorpay_owner_confirmed_by = NULL, razorpay_beneficiary_masked = NULL,
                owner_confirmed_by = ?, owner_confirmed_at = ?, owner_confirmation_note = ?, updated_at = ?
            WHERE id = ?
            """,
            (owner_id, now, payload.note.strip(), now, account_id),
        )
        has_verified = con.execute(
            "SELECT 1 FROM supplier_accounts WHERE supplier_id = ? AND is_trusted = 1 AND verification_status = 'verified'",
            (supplier_id,),
        ).fetchone()
        if not has_verified:
            con.execute("UPDATE suppliers SET verification_status = 'rejected', updated_at = ? WHERE id = ?", (now, supplier_id))
        database.log_audit(
            con, shop_id, actor_user_id=owner_id,
            event_type="supplier_verification_rejected", decision="Rejected",
            reason=f"Verification rejected for account {acc['account_ref']} ({sup['name']}). {payload.note.strip()}",
            is_demo=int(acc["is_demo"]), metadata={"supplier_id": supplier_id, "account_id": account_id}, created_at=now,
        )
        updated = dict(con.execute("SELECT * FROM supplier_accounts WHERE id = ?", (account_id,)).fetchone())
        return {"account": updated}


# ---------------------------------------------------------------------------
# Multi-Product Purchase Orders & Order Items CRUD
# ---------------------------------------------------------------------------

@app.get("/api/purchase-orders")
def list_purchase_orders(
    include_demo: bool = True,
    status: str | None = None,
    supplier_id: int | None = None,
):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        orders = _fetch_orders(con, shop_id, include_demo=include_demo)
        if status:
            orders = [o for o in orders if o["status"].lower() == status.lower() or o["settlement"].lower() == status.lower()]
        if supplier_id is not None:
            orders = [o for o in orders if o["supplier_id"] == supplier_id]
        return {"purchase_orders": orders}


@app.get("/api/purchase-orders/{po_id}")
def get_purchase_order(po_id: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        row = _get_po_with_account(con, shop_id, po_id)
        require(row is not None, "Purchase order not found.", 404)
        receipt_info = _compute_po_receipt_status(con, po_id)
        grns = con.execute(
            "SELECT * FROM goods_received WHERE purchase_order_id = ? ORDER BY id DESC",
            (po_id,),
        ).fetchall()
        grn_list: list[dict[str, Any]] = []
        for g in grns:
            g_items = con.execute(
                """
                SELECT gi.*, oi.item_name, oi.unit
                FROM goods_received_items gi
                JOIN order_items oi ON oi.id = gi.order_item_id
                WHERE gi.goods_received_id = ?
                ORDER BY gi.id ASC
                """,
                (int(g["id"]),),
            ).fetchall()
            grn_list.append({**dict(g), "items": [dict(i) for i in g_items]})
        return {
            "purchase_order": _serialize_order(row, item_count=len(receipt_info["items"]), delivery_status=receipt_info["overall_status"]),
            "items": receipt_info["items"],
            "delivery_status": receipt_info["overall_status"],
            "goods_received": grn_list,
        }


@app.get("/api/purchase-orders/{po_id}/receipt-status")
def get_purchase_order_receipt_status(po_id: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        row = _get_po_with_account(con, shop_id, po_id)
        require(row is not None, "Purchase order not found.", 404)
        receipt_info = _compute_po_receipt_status(con, po_id)
        return {
            "purchase_order": _serialize_order(row, item_count=len(receipt_info["items"]), delivery_status=receipt_info["overall_status"]),
            "items": receipt_info["items"],
            "overall_status": receipt_info["overall_status"],
            "next_grn_number": database.next_grn_number(con, shop_id),
            "today": today_iso(),
        }


@app.post("/api/purchase-orders", status_code=201)
def create_purchase_order(payload: PurchaseOrderCreate):
    """Create a multi-product PO and all order_items atomically. Never auto-creates GRNs."""
    ensure_db()
    now = utc_now()
    is_demo = 1 if payload.is_demo else 0
    try:
        with database.transaction(db) as con:
            owner_id, shop_id = database.get_default_context(con)
            sup = con.execute(
                "SELECT * FROM suppliers WHERE id = ? AND shop_id = ?",
                (payload.supplier_id, shop_id),
            ).fetchone()
            require(sup is not None, "Supplier not found.", 404)

            if payload.trusted_account_id is not None:
                acc = con.execute(
                    "SELECT * FROM supplier_accounts WHERE id = ? AND supplier_id = ?",
                    (payload.trusted_account_id, payload.supplier_id),
                ).fetchone()
            else:
                acc = con.execute(
                    """
                    SELECT * FROM supplier_accounts
                    WHERE supplier_id = ?
                    ORDER BY is_trusted DESC, is_primary DESC, id ASC
                    LIMIT 1
                    """,
                    (payload.supplier_id,),
                ).fetchone()
            require(acc is not None, "Add a payment account reference for this supplier before creating a purchase order.", 400)

            po_number = norm(payload.po_number) if payload.po_number and payload.po_number.strip() else database.next_po_number(con, shop_id)

            # Independently recalculate all line totals and grand total using Decimal arithmetic.
            computed_items: list[dict[str, Any]] = []
            computed_grand_total = 0
            for idx, item in enumerate(payload.items, start=1):
                qty = _validate_qty(item.quantity, allow_zero=False)
                expected_line_paise = calc_line_total_paise(qty, item.unit_price_paise)
                if item.line_total_paise is not None and int(item.line_total_paise) != expected_line_paise:
                    raise HTTPException(
                        400,
                        f"Line total mismatch for '{item.item_name}': expected {_format_inr(expected_line_paise)}, received {_format_inr(item.line_total_paise)}.",
                    )
                computed_grand_total += expected_line_paise
                computed_items.append(
                    {
                        "line_no": item.line_no or idx,
                        "item_name": item.item_name.strip(),
                        "description": item.description.strip() if item.description and item.description.strip() else None,
                        "sku": item.sku.strip() if item.sku and item.sku.strip() else None,
                        "quantity": float(qty),
                        "unit": item.unit.strip(),
                        "unit_price_paise": int(item.unit_price_paise),
                        "line_total_paise": expected_line_paise,
                    }
                )

            if computed_items:
                if payload.total_paise is not None and int(payload.total_paise) != computed_grand_total:
                    raise HTTPException(
                        400,
                        f"Grand total mismatch: expected {_format_inr(computed_grand_total)}, received {_format_inr(payload.total_paise)}.",
                    )
                total_paise = computed_grand_total
            else:
                require(payload.total_paise is not None and payload.total_paise > 0, "Add at least one product line item.", 400)
                total_paise = int(payload.total_paise)

            require(total_paise > 0, "Purchase order grand total must be greater than zero.", 400)
            order_date = payload.order_date or today_iso()

            cur = con.execute(
                """
                INSERT INTO purchase_orders (
                    shop_id, supplier_id, trusted_account_id, po_number, total_paise,
                    status, order_date, expected_date, notes, is_demo, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?)
                """,
                (
                    shop_id, payload.supplier_id, int(acc["id"]), po_number, total_paise,
                    order_date, payload.expected_date, payload.notes, is_demo, now, now,
                ),
            )
            po_id = int(cur.lastrowid)

            for it in computed_items:
                con.execute(
                    """
                    INSERT INTO order_items (
                        purchase_order_id, line_no, item_name, description, sku,
                        quantity, unit, unit_price_paise, line_total_paise,
                        is_legacy_incomplete, is_demo, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        po_id, it["line_no"], it["item_name"], it["description"], it["sku"],
                        it["quantity"], it["unit"], it["unit_price_paise"], it["line_total_paise"],
                        is_demo, now, now,
                    ),
                )

            database.log_audit(
                con, shop_id, purchase_order_id=po_id, actor_user_id=owner_id,
                event_type="purchase_order_created", decision="Created",
                reason=(
                    f"Created {po_number} for {sup['name']} with {len(computed_items)} item(s) "
                    f"({_format_inr(total_paise)}, account {acc['account_ref']})."
                ),
                amount_paise=total_paise, is_demo=is_demo, created_at=now,
            )
            row = _get_po_with_account(con, shop_id, po_id)
            rec = _compute_po_receipt_status(con, po_id)
            return {
                "purchase_order": _serialize_order(row, item_count=len(rec["items"]), delivery_status=rec["overall_status"]),
                "items": rec["items"],
            }
    except database.INTEGRITY_ERRORS as exc:
        _handle_integrity(exc, "Purchase order number or item line already exists.")


@app.put("/api/purchase-orders/{po_id}")
def update_purchase_order(po_id: int, payload: PurchaseOrderUpdate):
    ensure_db()
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        existing = _get_po_with_account(con, shop_id, po_id)
        require(existing is not None, "Purchase order not found.", 404)
        require(existing["status"] != "paid", "Paid purchase orders cannot be modified.", 409)
        fields = payload.model_dump(exclude_unset=True)
        updates = ["updated_at = ?"]
        params: list[Any] = [now]
        if "trusted_account_id" in fields and fields["trusted_account_id"] is not None:
            acc = con.execute(
                "SELECT id FROM supplier_accounts WHERE id = ? AND supplier_id = ?",
                (fields["trusted_account_id"], int(existing["supplier_id"])),
            ).fetchone()
            require(acc is not None, "Selected account does not belong to this supplier.", 400)
            updates.append("trusted_account_id = ?")
            params.append(fields["trusted_account_id"])
        for col in ("total_paise", "status", "expected_date", "notes"):
            if col in fields and (col != "total_paise" or fields[col] is not None):
                updates.append(f"{col} = ?")
                params.append(fields[col])
        params.append(po_id)
        con.execute(f"UPDATE purchase_orders SET {', '.join(updates)} WHERE id = ?", params)
        updated = _get_po_with_account(con, shop_id, po_id)
        database.log_audit(
            con, shop_id, purchase_order_id=po_id, actor_user_id=owner_id,
            event_type="purchase_order_updated", decision="Updated",
            reason=f"Updated {updated['po_number']}.",
            amount_paise=int(updated["total_paise"]), is_demo=int(updated["is_demo"]), created_at=now,
        )
        return {"purchase_order": _serialize_order(updated)}


@app.delete("/api/purchase-orders/{po_id}")
def delete_purchase_order(po_id: int):
    ensure_db()
    now = utc_now()
    try:
        with database.transaction(db) as con:
            owner_id, shop_id = database.get_default_context(con)
            existing = con.execute(
                "SELECT * FROM purchase_orders WHERE id = ? AND shop_id = ?", (po_id, shop_id)
            ).fetchone()
            require(existing is not None, "Purchase order not found.", 404)
            require(existing["status"] != "paid", "Paid purchase orders cannot be deleted.", 409)
            con.execute("DELETE FROM purchase_orders WHERE id = ? AND shop_id = ?", (po_id, shop_id))
            database.log_audit(
                con, shop_id, actor_user_id=owner_id,
                event_type="purchase_order_deleted", decision="Deleted",
                reason=f"Deleted purchase order {existing['po_number']}.",
                amount_paise=int(existing["total_paise"]), is_demo=int(existing["is_demo"]), created_at=now,
            )
            return {"deleted": True, "id": po_id}
    except database.INTEGRITY_ERRORS as exc:
        _handle_integrity(exc, "Cannot delete purchase order referenced by goods received or payments.")


@app.get("/api/purchase-orders/{po_id}/items")
def list_order_items(po_id: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        po = con.execute("SELECT id FROM purchase_orders WHERE id = ? AND shop_id = ?", (po_id, shop_id)).fetchone()
        require(po is not None, "Purchase order not found.", 404)
        rows = con.execute(
            "SELECT * FROM order_items WHERE purchase_order_id = ? ORDER BY line_no ASC, id ASC", (po_id,)
        ).fetchall()
        return {"items": [dict(r) for r in rows]}


@app.post("/api/purchase-orders/{po_id}/items", status_code=201)
def create_order_item(po_id: int, payload: OrderItemCreate):
    ensure_db()
    now = utc_now()
    try:
        with database.transaction(db) as con:
            _, shop_id = database.get_default_context(con)
            po = con.execute("SELECT * FROM purchase_orders WHERE id = ? AND shop_id = ?", (po_id, shop_id)).fetchone()
            require(po is not None, "Purchase order not found.", 404)
            require(po["status"] != "paid", "Cannot add items to a paid purchase order.", 409)
            qty = _validate_qty(payload.quantity, allow_zero=False)
            line_total = calc_line_total_paise(qty, payload.unit_price_paise)
            if payload.line_total_paise is not None and int(payload.line_total_paise) != line_total:
                raise HTTPException(400, f"Line total mismatch: expected {_format_inr(line_total)}.")
            next_line = payload.line_no or (
                int(con.execute("SELECT COALESCE(MAX(line_no), 0) FROM order_items WHERE purchase_order_id = ?", (po_id,)).fetchone()[0]) + 1
            )
            cur = con.execute(
                """
                INSERT INTO order_items (
                    purchase_order_id, line_no, item_name, description, sku,
                    quantity, unit, unit_price_paise, line_total_paise, is_demo, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    po_id, next_line, payload.item_name.strip(),
                    payload.description.strip() if payload.description else None,
                    payload.sku, float(qty), payload.unit.strip(),
                    payload.unit_price_paise, line_total, 1 if payload.is_demo else 0, now, now,
                ),
            )
            if payload.sync_total:
                total = int(con.execute("SELECT COALESCE(SUM(line_total_paise), 0) FROM order_items WHERE purchase_order_id = ?", (po_id,)).fetchone()[0])
                if total > 0:
                    con.execute("UPDATE purchase_orders SET total_paise = ?, updated_at = ? WHERE id = ?", (total, now, po_id))
            item = dict(con.execute("SELECT * FROM order_items WHERE id = ?", (int(cur.lastrowid),)).fetchone())
            return {"item": item}
    except database.INTEGRITY_ERRORS as exc:
        _handle_integrity(exc, "Line number already exists on this purchase order.")


@app.put("/api/order-items/{item_id}")
def update_order_item(item_id: int, payload: OrderItemUpdate):
    ensure_db()
    now = utc_now()
    with database.transaction(db) as con:
        _, shop_id = database.get_default_context(con)
        item = con.execute(
            """
            SELECT oi.*, po.shop_id, po.status AS po_status
            FROM order_items oi JOIN purchase_orders po ON po.id = oi.purchase_order_id
            WHERE oi.id = ? AND po.shop_id = ?
            """,
            (item_id, shop_id),
        ).fetchone()
        require(item is not None, "Order item not found.", 404)
        require(item["po_status"] != "paid", "Cannot edit items on a paid purchase order.", 409)
        fields = payload.model_dump(exclude_unset=True)
        qty = _validate_qty(fields.get("quantity", item["quantity"]), allow_zero=False)
        unit_price = int(fields.get("unit_price_paise", item["unit_price_paise"]))
        line_total = calc_line_total_paise(qty, unit_price)
        con.execute(
            """
            UPDATE order_items
            SET item_name = ?, description = ?, sku = ?, quantity = ?, unit = ?,
                unit_price_paise = ?, line_total_paise = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                str(fields.get("item_name", item["item_name"])).strip(),
                fields.get("description", item["description"]),
                fields.get("sku", item["sku"]),
                float(qty), str(fields.get("unit", item["unit"])).strip(),
                unit_price, line_total, now, item_id,
            ),
        )
        if payload.sync_total:
            po_id = int(item["purchase_order_id"])
            total = int(con.execute("SELECT COALESCE(SUM(line_total_paise), 0) FROM order_items WHERE purchase_order_id = ?", (po_id,)).fetchone()[0])
            if total > 0:
                con.execute("UPDATE purchase_orders SET total_paise = ?, updated_at = ? WHERE id = ?", (total, now, po_id))
        updated = dict(con.execute("SELECT * FROM order_items WHERE id = ?", (item_id,)).fetchone())
        return {"item": updated}


@app.delete("/api/order-items/{item_id}")
def delete_order_item(item_id: int):
    ensure_db()
    with database.transaction(db) as con:
        _, shop_id = database.get_default_context(con)
        item = con.execute(
            """
            SELECT oi.id, po.status AS po_status
            FROM order_items oi JOIN purchase_orders po ON po.id = oi.purchase_order_id
            WHERE oi.id = ? AND po.shop_id = ?
            """,
            (item_id, shop_id),
        ).fetchone()
        require(item is not None, "Order item not found.", 404)
        require(item["po_status"] != "paid", "Cannot delete items on a paid purchase order.", 409)
        con.execute("DELETE FROM order_items WHERE id = ?", (item_id,))
        return {"deleted": True, "id": item_id}


# ---------------------------------------------------------------------------
# Multi-Product Goods Received Notes (GRN) CRUD
# ---------------------------------------------------------------------------

@app.get("/api/goods-received")
def list_goods_received(
    purchase_order_id: int | None = None,
    include_demo: bool = True,
):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        where = ["g.shop_id = ?"]
        params: list[Any] = [shop_id]
        if not include_demo:
            where.append("g.is_demo = 0")
        if purchase_order_id is not None:
            where.append("g.purchase_order_id = ?")
            params.append(purchase_order_id)
        rows = con.execute(
            f"""
            SELECT g.*, po.po_number, s.name AS supplier_name
            FROM goods_received g
            JOIN purchase_orders po ON po.id = g.purchase_order_id
            JOIN suppliers s ON s.id = po.supplier_id
            WHERE {' AND '.join(where)}
            ORDER BY g.id DESC
            """,
            params,
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            g_items = con.execute(
                """
                SELECT gi.*, oi.item_name, oi.unit, oi.quantity AS ordered_qty
                FROM goods_received_items gi
                JOIN order_items oi ON oi.id = gi.order_item_id
                WHERE gi.goods_received_id = ?
                ORDER BY oi.line_no ASC, gi.id ASC
                """,
                (int(r["id"]),),
            ).fetchall()
            out.append({**dict(r), "items": [dict(i) for i in g_items]})
        return {"goods_received": out}


@app.post("/api/goods-received", status_code=201)
def create_goods_received(payload: GoodsReceivedCreate):
    """Record a product-level GRN supporting partial/multiple deliveries and duplicate prevention."""
    ensure_db()
    now = utc_now()
    try:
        with database.transaction(db) as con:
            owner_id, shop_id = database.get_default_context(con)
            po = con.execute(
                "SELECT * FROM purchase_orders WHERE id = ? AND shop_id = ?",
                (payload.purchase_order_id, shop_id),
            ).fetchone()
            require(po is not None, "Purchase order not found.", 404)

            grn_number = (
                norm(payload.grn_number)
                if payload.grn_number and payload.grn_number.strip()
                else database.next_grn_number(con, shop_id)
            )
            delivery_date = payload.delivery_date or (payload.received_at[:10] if payload.received_at else today_iso())

            # Support legacy single-item payload fallback cleanly
            item_inputs = list(payload.items)
            if not item_inputs and payload.order_item_id is not None and payload.received_qty is not None:
                dam = payload.received_qty if payload.condition in ("damaged", "rejected") else 0
                item_inputs = [
                    GoodsReceivedItemInput(
                        order_item_id=payload.order_item_id,
                        received_qty=payload.received_qty,
                        damaged_qty=dam,
                        notes=payload.notes,
                    )
                ]

            if item_inputs:
                total_received_batch = Decimal("0")
                prepared_lines: list[dict[str, Any]] = []
                seen_items: set[int] = set()
                receipt_before = _compute_po_receipt_status(con, payload.purchase_order_id)
                by_item_id = {it["order_item_id"]: it for it in receipt_before["items"]}

                for inp in item_inputs:
                    require(inp.order_item_id not in seen_items, "Duplicate product line in the same GRN submission.", 400)
                    seen_items.add(inp.order_item_id)
                    po_it = by_item_id.get(inp.order_item_id)
                    require(po_it is not None, f"Order item #{inp.order_item_id} does not belong to {po['po_number']}.", 400)

                    rec_q = _validate_qty(inp.received_qty, allow_zero=True)
                    dam_q = _validate_qty(inp.damaged_qty, allow_zero=True)
                    require(dam_q <= rec_q, f"Damaged/rejected quantity cannot exceed received quantity for {po_it['item_name']}.", 400)
                    acc_q = rec_q - dam_q
                    ord_q = quantize_qty(po_it["ordered_qty"])
                    prev_acc = quantize_qty(po_it["previously_accepted_qty"])
                    prev_dam = quantize_qty(po_it["previously_damaged_qty"])

                    if prev_acc + acc_q > ord_q:
                        raise HTTPException(
                            400,
                            (
                                f"Cumulative accepted quantity ({fmt_qty(prev_acc + acc_q)} {po_it['unit']}) "
                                f"exceeds ordered quantity ({fmt_qty(ord_q)} {po_it['unit']}) for {po_it['item_name']}."
                            ),
                        )

                    if rec_q == 0 and dam_q == 0:
                        continue

                    total_received_batch += rec_q
                    new_acc_total = prev_acc + acc_q
                    new_dam_total = prev_dam + dam_q
                    if new_acc_total >= ord_q:
                        line_status = "Fully Received"
                    elif new_acc_total > 0:
                        line_status = "Partially Received"
                    elif new_dam_total > 0:
                        line_status = "Rejected"
                    else:
                        line_status = "Not Received"

                    prepared_lines.append(
                        {
                            "order_item_id": inp.order_item_id,
                            "item_name": po_it["item_name"],
                            "received_qty": float(rec_q),
                            "damaged_qty": float(dam_q),
                            "accepted_qty": float(acc_q),
                            "delivery_status": line_status,
                            "notes": inp.notes.strip() if inp.notes else None,
                        }
                    )

                require(prepared_lines and total_received_batch > 0, "Enter received quantity greater than zero for at least one product.", 400)

                # Derive header condition from line quantities
                sum_dam = sum(Decimal(str(x["damaged_qty"])) for x in prepared_lines)
                sum_acc = sum(Decimal(str(x["accepted_qty"])) for x in prepared_lines)
                if sum_acc == 0 and sum_dam > 0:
                    hdr_condition = "rejected"
                elif sum_dam > 0:
                    hdr_condition = "partial"
                else:
                    hdr_condition = "accepted"

                cur = con.execute(
                    """
                    INSERT INTO goods_received (
                        shop_id, purchase_order_id, order_item_id, grn_number, received_qty,
                        condition, overall_status, delivery_date, received_by, received_at,
                        notes, is_legacy_incomplete, is_demo, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'Partially Received', ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        shop_id, payload.purchase_order_id,
                        prepared_lines[0]["order_item_id"] if len(prepared_lines) == 1 else None,
                        grn_number, float(total_received_batch), hdr_condition,
                        delivery_date, owner_id, payload.received_at or now,
                        payload.notes, 1 if payload.is_demo else 0, now, now,
                    ),
                )
                grn_id = int(cur.lastrowid)

                for ln in prepared_lines:
                    con.execute(
                        """
                        INSERT INTO goods_received_items (
                            goods_received_id, purchase_order_id, order_item_id,
                            received_qty, damaged_qty, accepted_qty, delivery_status,
                            notes, is_demo, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            grn_id, payload.purchase_order_id, ln["order_item_id"],
                            ln["received_qty"], ln["damaged_qty"], ln["accepted_qty"],
                            ln["delivery_status"], ln["notes"], 1 if payload.is_demo else 0, now,
                        ),
                    )

                after = _compute_po_receipt_status(con, payload.purchase_order_id)
                con.execute(
                    "UPDATE goods_received SET overall_status = ?, updated_at = ? WHERE id = ?",
                    (after["overall_status"], now, grn_id),
                )
                if after["overall_status"] == "Partially Received":
                    con.execute("UPDATE goods_received SET condition = CASE WHEN condition = 'accepted' THEN 'partial' ELSE condition END WHERE id = ?", (grn_id,))

                database.log_audit(
                    con, shop_id, purchase_order_id=payload.purchase_order_id, actor_user_id=owner_id,
                    event_type="goods_received_created", decision=after["overall_status"],
                    reason=(
                        f"Recorded {grn_number} for {po['po_number']} ({len(prepared_lines)} item(s), "
                        f"total qty {fmt_qty(total_received_batch)}). Delivery status: {after['overall_status']}."
                    ),
                    is_demo=1 if payload.is_demo else 0,
                    metadata={"grn_id": grn_id, "grn_number": grn_number, "overall_status": after["overall_status"]},
                    created_at=now,
                )
                grn_row = dict(con.execute("SELECT * FROM goods_received WHERE id = ?", (grn_id,)).fetchone())
                g_items = [
                    dict(x)
                    for x in con.execute(
                        "SELECT gi.*, oi.item_name, oi.unit FROM goods_received_items gi JOIN order_items oi ON oi.id = gi.order_item_id WHERE gi.goods_received_id = ?",
                        (grn_id,),
                    ).fetchall()
                ]
                return {"goods_received": {**grn_row, "items": g_items}, "po_receipt_status": after}

            # Fallback if called without items and without order_item_id
            require(False, "Select a purchase order with items and enter received quantities.", 400)
    except database.INTEGRITY_ERRORS as exc:
        _handle_integrity(exc, "Duplicate GRN number or receipt line already exists.")


@app.put("/api/goods-received/{grn_id}")
def update_goods_received(grn_id: int, payload: GoodsReceivedUpdate):
    ensure_db()
    with database.transaction(db) as con:
        _, shop_id = database.get_default_context(con)
        existing = con.execute("SELECT * FROM goods_received WHERE id = ? AND shop_id = ?", (grn_id, shop_id)).fetchone()
        require(existing is not None, "Goods received record not found.", 404)
        fields = payload.model_dump(exclude_unset=True)
        new_qty = float(_validate_qty(fields.get("received_qty", existing["received_qty"]), allow_zero=True))
        con.execute(
            "UPDATE goods_received SET received_qty = ?, condition = ?, notes = ?, updated_at = ? WHERE id = ?",
            (new_qty, fields.get("condition", existing["condition"]), fields.get("notes", existing["notes"]), utc_now(), grn_id),
        )
        updated = dict(con.execute("SELECT * FROM goods_received WHERE id = ?", (grn_id,)).fetchone())
        return {"goods_received": updated}


@app.delete("/api/goods-received/{grn_id}")
def delete_goods_received(grn_id: int):
    ensure_db()
    with database.transaction(db) as con:
        _, shop_id = database.get_default_context(con)
        existing = con.execute("SELECT id FROM goods_received WHERE id = ? AND shop_id = ?", (grn_id, shop_id)).fetchone()
        require(existing is not None, "Goods received record not found.", 404)
        con.execute("DELETE FROM goods_received WHERE id = ?", (grn_id,))
        return {"deleted": True, "id": grn_id}


# ---------------------------------------------------------------------------
# Invoices CRUD & Re-evaluation
# ---------------------------------------------------------------------------

@app.get("/api/invoices")
def list_invoices(
    status: str | None = None,
    search: str | None = None,
    include_demo: bool = True,
):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        where = ["shop_id = ?"]
        params: list[Any] = [shop_id]
        if not include_demo:
            where.append("is_demo = 0")
        if status and status != "All":
            where.append("status = ?")
            params.append(status)
        if search and search.strip():
            like = f"%{search.strip()}%"
            where.append("(invoice_number LIKE ? OR supplier_name_raw LIKE ? OR po_number_raw LIKE ? OR reason LIKE ?)")
            params.extend([like, like, like, like])
        rows = con.execute(f"SELECT * FROM invoices WHERE {' AND '.join(where)} ORDER BY id ASC", params).fetchall()
        return {"invoices": [_serialize_invoice_row(r) for r in rows]}


@app.get("/api/invoices/{invoice_id}")
def get_invoice(invoice_id: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        inv = con.execute("SELECT * FROM invoices WHERE id = ? AND shop_id = ?", (invoice_id, shop_id)).fetchone()
        require(inv is not None, "Invoice not found.", 404)
        items = con.execute("SELECT * FROM invoice_items WHERE invoice_id = ? ORDER BY line_no ASC", (invoice_id,)).fetchall()
        approvals = con.execute("SELECT * FROM approvals WHERE invoice_id = ? ORDER BY id DESC", (invoice_id,)).fetchall()
        payment = con.execute("SELECT * FROM payments WHERE invoice_id = ? LIMIT 1", (invoice_id,)).fetchone()
        return {
            "invoice": _serialize_invoice_row(inv),
            "items": [dict(i) for i in items],
            "approvals": [dict(a) for a in approvals],
            "payment": _row_to_dict(payment),
        }


@app.post("/api/invoices/extract")
def extract_invoice_document(
    file: UploadFile,
    use_gemini: bool = Form(default=False),
    consent: bool = Form(default=False),
):
    """Upload a synthetic invoice document, store it in protected local storage, and return structured extraction."""
    if _cloud_uploads_disabled():
        raise HTTPException(
            503,
            "Document uploads are disabled in cloud deployments until persistent object storage is configured. Use Manual Itemized Entry or run locally.",
        )
    ensure_db()
    if use_gemini and not consent:
        raise HTTPException(
            400,
            "Explicit user consent is required before sending a synthetic document to the external Gemini API.",
        )
    data = file.file.read(4000001)
    if not 0 < len(data) <= 4000000:
        raise HTTPException(422, "Choose a non-empty file up to 4 MB.")
    orig_name = Path(file.filename or "invoice").name[:180]
    sha256 = hashlib.sha256(data).hexdigest()

    result = extract_structured_invoice(data, filename=orig_name, use_gemini=use_gemini)

    ext = {
        "application/pdf": ".pdf",
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "text/plain": ".txt",
    }.get(result["mime_type"], ".bin")
    stored_filename = f"{uuid.uuid4().hex}{ext}"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    (uploads_dir / stored_filename).write_bytes(data)

    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        cur = con.execute(
            """
            INSERT INTO invoice_documents (
                shop_id, invoice_id, original_filename, stored_filename, mime_type,
                size_bytes, sha256, page_count, extraction_method,
                extracted_json, calculated_json, uncertain_fields_json, warnings_json,
                consent_given, is_demo, created_at
            ) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                shop_id, orig_name, stored_filename, result["mime_type"],
                len(data), sha256, result["page_count"], result["extraction_method"],
                json.dumps(result["extracted"]), json.dumps(result["calculated"]),
                json.dumps(result["uncertain_fields"]), json.dumps(result["warnings"]),
                1 if consent else 0, now,
            ),
        )
        doc_id = int(cur.lastrowid)
        database.log_audit(
            con, shop_id, actor_user_id=owner_id,
            event_type="document_extracted", decision="Extracted",
            reason=f"Extracted '{orig_name}' via {result['extraction_method']} (doc #{doc_id}). No payment executed.",
            metadata={"document_id": doc_id, "sha256": sha256, "use_gemini": use_gemini},
            is_demo=0, created_at=now,
        )

    return {
        "document_id": doc_id,
        "original_filename": orig_name,
        "mime_type": result["mime_type"],
        "page_count": result["page_count"],
        "extraction_method": result["extraction_method"],
        "raw_text": result["raw_text"],
        "extracted": result["extracted"],
        "calculated": result["calculated"],
        "uncertain_fields": result["uncertain_fields"],
        "warnings": result["warnings"],
        "sha256": sha256,
    }


@app.get("/api/documents/{doc_id}/file")
def get_protected_document_file(doc_id: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        row = con.execute(
            "SELECT * FROM invoice_documents WHERE id = ? AND shop_id = ?", (doc_id, shop_id)
        ).fetchone()
        require(row is not None, "Document not found.", 404)
    path = (uploads_dir / row["stored_filename"]).resolve()
    require(path.parent == uploads_dir.resolve() and path.exists(), "Stored document file not found.", 404)
    return Response(
        content=path.read_bytes(),
        media_type=row["mime_type"],
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "inline",
        },
    )


@app.get("/api/documents/{doc_id}/page/{page_number}")
def get_protected_document_page(doc_id: int, page_number: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        row = con.execute(
            "SELECT * FROM invoice_documents WHERE id = ? AND shop_id = ?", (doc_id, shop_id)
        ).fetchone()
        require(row is not None, "Document not found.", 404)
    path = (uploads_dir / row["stored_filename"]).resolve()
    require(path.parent == uploads_dir.resolve() and path.exists(), "Stored document file not found.", 404)
    png_bytes = render_document_page_png(path.read_bytes(), row["mime_type"], page_number)
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.post("/api/invoices", status_code=201)
def create_invoice(payload: InvoiceCreate):
    ensure_db()
    items_list: list[dict[str, Any]] = []
    calc_total_paise = 0
    for idx, it in enumerate(payload.items, start=1):
        qty = _validate_qty(it.quantity, allow_zero=False)
        line_total = it.line_total_paise if it.line_total_paise is not None else calc_line_total_paise(qty, it.unit_price_paise)
        calc_total_paise += line_total
        items_list.append(
            {
                "order_item_id": it.order_item_id,
                "line_no": it.line_no or idx,
                "item_name": it.item_name.strip(),
                "description": it.description,
                "quantity": float(qty),
                "unit": it.unit.strip(),
                "unit_price_paise": int(it.unit_price_paise),
                "line_total_paise": int(line_total),
            }
        )

    if payload.raw and payload.raw.strip():
        raw_text = payload.raw.strip()
    else:
        total_paise = payload.amount_paise if payload.amount_paise is not None else (calc_total_paise if items_list else None)
        if not (all([payload.invoice_number, payload.supplier, payload.po_number, payload.account_ref]) and total_paise is not None):
            if payload.document_id is None:
                raise HTTPException(400, "Provide either raw invoice text or all structured invoice fields.")
            total_paise = total_paise if total_paise is not None else 0
        rupees = paise_to_rupees(total_paise or 0)
        raw_text = "\n".join(
            [
                f"Invoice: {payload.invoice_number or ''}",
                f"Supplier: {payload.supplier or ''}",
                f"Order: {payload.po_number or ''}",
                f"Amount: {int(rupees) if isinstance(rupees, int) else rupees}",
                f"Account: {payload.account_ref or ''}",
            ]
        )

    meta_updates: dict[str, Any] = {}
    for col, val in (
        ("extraction_method", payload.extraction_method),
        ("invoice_date", payload.invoice_date),
        ("currency", payload.currency),
        ("subtotal_paise", payload.subtotal_paise),
        ("tax_paise", payload.tax_paise),
        ("discount_paise", payload.discount_paise),
        ("extracted_json", json.dumps(payload.extracted_json) if payload.extracted_json is not None else None),
        ("calculated_json", json.dumps(payload.calculated_json) if payload.calculated_json is not None else None),
        ("uncertain_fields_json", json.dumps(payload.uncertain_fields) if payload.uncertain_fields else None),
    ):
        if val is not None:
            meta_updates[col] = val

    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        # Attach document_id and extraction metadata BEFORE _decide_invoice runs so
        # decision & payout reservation happen strictly once (prevents self-duplicate bug).
        inv = _create_and_decide_invoice(
            con, shop_id, owner_id, raw_text, payload.day_label,
            source="api", is_demo=1 if payload.is_demo else 0, items=items_list or None,
            metadata_updates=meta_updates or None,
            document_id=payload.document_id,
        )
        _rotate_version(con, shop_id)
        pending_pid = inv.pop("_pending_dispatch_payment_id", None)
        pending_prov = inv.pop("_pending_dispatch_provider", None)
        inv_id_final = int(inv["db_id"])
    if pending_pid is not None:
        _dispatch_reserved_payout(pending_pid, pending_prov, actor_user_id=owner_id)
        with database.connection(db) as con:
            inv = _serialize_invoice_row(con.execute("SELECT * FROM invoices WHERE id = ?", (inv_id_final,)).fetchone())
    return {"invoice": inv}


@app.post("/api/invoices/{invoice_id}/correct")
def correct_invoice(invoice_id: int, payload: InvoiceCorrectionRequest):
    """Controlled correction workflow: preserves original values, logs reason, re-runs checks.

    Never overwrites trusted supplier payment accounts in `supplier_accounts`.
    """
    ensure_db()
    sensitive_fields = {"claimed_account_ref", "payment_account", "supplier_name_raw", "supplier_name", "po_number_raw", "purchase_order_number", "amount_paise", "grand_total"}
    allowed_map = {
        "invoice_number": ("invoice_number", lambda v: norm(v or "")),
        "supplier_name": ("supplier_name_raw", lambda v: norm(v or "")),
        "supplier_name_raw": ("supplier_name_raw", lambda v: norm(v or "")),
        "purchase_order_number": ("po_number_raw", lambda v: norm(v or "")),
        "po_number_raw": ("po_number_raw", lambda v: norm(v or "")),
        "payment_account": ("claimed_account_ref", lambda v: norm(v or "")),
        "claimed_account_ref": ("claimed_account_ref", lambda v: norm(v or "")),
        "invoice_date": ("invoice_date", lambda v: (v or "").strip() or None),
        "grand_total": ("amount_paise", lambda v: rupees_to_paise(v or 0)),
        "amount_paise": ("amount_paise", lambda v: int(v or 0)),
    }
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        inv = con.execute("SELECT * FROM invoices WHERE id = ? AND shop_id = ?", (invoice_id, shop_id)).fetchone()
        require(inv is not None, "Invoice not found.", 404)
        require(inv["status"] != "Paid", "Paid invoices cannot be corrected.", 409)
        active_pay = con.execute(
            "SELECT id, status FROM payments WHERE invoice_id = ? AND status IN ('processing', 'succeeded', 'simulated_paid') LIMIT 1",
            (invoice_id,),
        ).fetchone()
        require(
            active_pay is None,
            f"Cannot correct invoice while payment #{active_pay['id']} is {active_pay['status']}." if active_pay else "",
            409,
        )

        applied_changes: list[dict[str, Any]] = []
        sensitive_changed = False
        for c in payload.corrections:
            key = c.field_name.strip()
            require(key in allowed_map, f"Field '{key}' is not editable via controlled correction.", 400)
            col, transform = allowed_map[key]
            orig_val = inv[col]
            new_val = transform(c.new_value)
            if str(orig_val) == str(new_val):
                continue
            is_sens = 1 if key in sensitive_fields else 0
            if is_sens:
                sensitive_changed = True
            con.execute(
                f"UPDATE invoices SET {col} = ?, has_corrections = 1, updated_at = ? WHERE id = ?",
                (new_val, now, invoice_id),
            )
            if col == "invoice_number":
                con.execute("UPDATE invoices SET canonical_invoice_number = ? WHERE id = ?", (canonical_inv(str(new_val)), invoice_id))
            con.execute(
                """
                INSERT INTO invoice_corrections (
                    shop_id, invoice_id, document_id, field_name, original_value,
                    corrected_value, reason, is_sensitive, corrected_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    shop_id, invoice_id, inv["document_id"], key,
                    None if orig_val is None else str(orig_val),
                    None if new_val is None else str(new_val),
                    c.reason.strip(), is_sens, owner_id, now,
                ),
            )
            applied_changes.append({"field": key, "from": orig_val, "to": new_val, "reason": c.reason.strip(), "is_sensitive": bool(is_sens)})

        require(applied_changes, "No field values were changed.", 400)
        unc = json.loads(inv["uncertain_fields_json"] or "[]")
        corrected_keys = {x["field"] for x in applied_changes}
        remaining_unc = [u for u in unc if u not in corrected_keys]
        con.execute("UPDATE invoices SET uncertain_fields_json = ?, errors_json = '[]' WHERE id = ?", (json.dumps(remaining_unc), invoice_id))

        database.log_audit(
            con, shop_id, invoice_id=invoice_id, purchase_order_id=inv["purchase_order_id"],
            actor_user_id=owner_id, event_type="invoice_corrected", decision="Corrected",
            reason=f"Owner recorded {len(applied_changes)} controlled correction(s) on {inv['invoice_number']}. Sensitive change: {sensitive_changed}.",
            invoice_number=inv["invoice_number"], amount_paise=int(inv["amount_paise"]),
            metadata={"changes": applied_changes}, is_demo=int(inv["is_demo"]), created_at=now,
        )

        updated_inv = _decide_invoice(con, shop_id, owner_id, invoice_id, approved=False, event_type="invoice_reevaluated")
        _rotate_version(con, shop_id)
        pending_pid = updated_inv.pop("_pending_dispatch_payment_id", None)
        pending_prov = updated_inv.pop("_pending_dispatch_provider", None)
    if pending_pid is not None:
        _dispatch_reserved_payout(pending_pid, pending_prov, actor_user_id=owner_id)
        with database.connection(db) as con:
            updated_inv = _serialize_invoice_row(con.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone())
    return {"invoice": updated_inv, "corrections": applied_changes, "sensitive_change": sensitive_changed}


@app.get("/api/invoices/{invoice_id}/corrections")
def list_invoice_corrections(invoice_id: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        inv = con.execute("SELECT id FROM invoices WHERE id = ? AND shop_id = ?", (invoice_id, shop_id)).fetchone()
        require(inv is not None, "Invoice not found.", 404)
        rows = con.execute(
            "SELECT * FROM invoice_corrections WHERE invoice_id = ? ORDER BY id DESC", (invoice_id,)
        ).fetchall()
        return {"corrections": [dict(r) for r in rows]}


@app.post("/api/invoices/{invoice_id}/re-evaluate")
def reevaluate_invoice(invoice_id: int):
    """Re-evaluate a held/review invoice against current DB receipts, verification, and budget."""
    ensure_db()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        inv = con.execute("SELECT * FROM invoices WHERE id = ? AND shop_id = ?", (invoice_id, shop_id)).fetchone()
        require(inv is not None, "Invoice not found.", 404)
        require(inv["status"] == "Review", "Only invoices in Review can be re-evaluated.", 409)
        active_pay = con.execute(
            "SELECT id, status, razorpay_payout_id, reference_id FROM payments WHERE invoice_id = ? AND status IN ('processing', 'succeeded', 'simulated_paid') LIMIT 1",
            (invoice_id,),
        ).fetchone()
        if active_pay is not None:
            ref = active_pay["razorpay_payout_id"] or active_pay["reference_id"] or f"#{active_pay['id']}"
            raise HTTPException(
                409,
                f"Cannot re-evaluate while payment {ref} is {active_pay['status']}. Use Refresh Status to reconcile provider settlement.",
            )
        result = _decide_invoice(con, shop_id, owner_id, invoice_id, approved=False, event_type="invoice_reevaluated")
        _rotate_version(con, shop_id)
        pending_pid = result.pop("_pending_dispatch_payment_id", None)
        pending_prov = result.pop("_pending_dispatch_provider", None)
    if pending_pid is not None:
        _dispatch_reserved_payout(pending_pid, pending_prov, actor_user_id=owner_id)
        with database.connection(db) as con:
            result = _serialize_invoice_row(con.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone())
    return {"invoice": result}


@app.put("/api/invoices/{invoice_id}")
def update_invoice(invoice_id: int, payload: InvoiceUpdate):
    ensure_db()
    now = utc_now()
    with database.transaction(db) as con:
        _, shop_id = database.get_default_context(con)
        inv = con.execute("SELECT * FROM invoices WHERE id = ? AND shop_id = ?", (invoice_id, shop_id)).fetchone()
        require(inv is not None, "Invoice not found.", 404)
        require(inv["status"] != "Paid", "Paid invoices cannot be modified.", 409)
        fields = payload.model_dump(exclude_unset=True)
        con.execute(
            "UPDATE invoices SET day_label = ?, reason = ?, updated_at = ? WHERE id = ?",
            (fields.get("day_label", inv["day_label"]), fields.get("reason", inv["reason"]), now, invoice_id),
        )
        _rotate_version(con, shop_id)
        updated = con.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        return {"invoice": _serialize_invoice_row(updated)}


@app.delete("/api/invoices/{invoice_id}")
def delete_invoice(invoice_id: int):
    ensure_db()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        inv = con.execute("SELECT * FROM invoices WHERE id = ? AND shop_id = ?", (invoice_id, shop_id)).fetchone()
        require(inv is not None, "Invoice not found.", 404)
        require(inv["status"] != "Paid", "Paid invoices cannot be deleted.", 409)
        po_id = inv["purchase_order_id"]
        con.execute("DELETE FROM invoices WHERE id = ? AND shop_id = ?", (invoice_id, shop_id))
        if po_id is not None:
            con.execute(
                """
                UPDATE purchase_orders
                SET status = CASE
                    WHEN EXISTS (SELECT 1 FROM payments p WHERE p.purchase_order_id = purchase_orders.id AND p.status = 'simulated_paid') THEN 'paid'
                    WHEN EXISTS (SELECT 1 FROM approvals a WHERE a.status = 'pending' AND a.invoice_id IN (SELECT id FROM invoices WHERE purchase_order_id = purchase_orders.id)) THEN 'reserved'
                    ELSE 'open'
                END,
                updated_at = ?
                WHERE id = ?
                """,
                (utc_now(), int(po_id)),
            )
        database.log_audit(
            con, shop_id, actor_user_id=owner_id, event_type="invoice_deleted", decision="Deleted",
            reason=f"Deleted invoice {inv['invoice_number']}.", invoice_number=inv["invoice_number"],
            amount_paise=int(inv["amount_paise"]), is_demo=int(inv["is_demo"]),
        )
        _rotate_version(con, shop_id)
        return {"deleted": True, "id": invoice_id}


# ---------------------------------------------------------------------------
# Payments (Read-only ledger)
# ---------------------------------------------------------------------------

@app.get("/api/payments")
def list_payments(include_demo: bool = True, purchase_order_id: int | None = None):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        where = ["p.shop_id = ?"]
        params: list[Any] = [shop_id]
        if not include_demo:
            where.append("p.is_demo = 0")
        if purchase_order_id is not None:
            where.append("p.purchase_order_id = ?")
            params.append(purchase_order_id)
        rows = con.execute(
            f"""
            SELECT p.*, po.po_number, s.name AS supplier_name, i.invoice_number
            FROM payments p
            JOIN purchase_orders po ON po.id = p.purchase_order_id
            JOIN suppliers s ON s.id = p.supplier_id
            JOIN invoices i ON i.id = p.invoice_id
            WHERE {' AND '.join(where)}
            ORDER BY p.id DESC
            """,
            params,
        ).fetchall()
        return {"payments": [{**dict(r), "amount": paise_to_rupees(int(r["amount_paise"]))} for r in rows]}


@app.get("/api/payments/{payment_id}")
def get_payment(payment_id: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        row = con.execute(
            """
            SELECT p.*, po.po_number, s.name AS supplier_name, i.invoice_number
            FROM payments p
            JOIN purchase_orders po ON po.id = p.purchase_order_id
            JOIN suppliers s ON s.id = p.supplier_id
            JOIN invoices i ON i.id = p.invoice_id
            WHERE p.id = ? AND p.shop_id = ?
            """,
            (payment_id, shop_id),
        ).fetchone()
        require(row is not None, "Payment not found.", 404)
        return {"payment": {**dict(row), "amount": paise_to_rupees(int(row["amount_paise"]))}}


# ---------------------------------------------------------------------------
# Weekly Budget CRUD
# ---------------------------------------------------------------------------

@app.get("/api/budget")
def get_budget():
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        budget = dict(database.get_active_budget(con, shop_id))
        summary = database.compute_budget_summary(con, shop_id)
        return {
            "budget": {
                **budget,
                "limit": paise_to_rupees(summary["limit_paise"]),
                "paid_paise": summary["paid_paise"], "paid": paise_to_rupees(summary["paid_paise"]),
                "processing_paise": summary["processing_paise"], "processing": paise_to_rupees(summary["processing_paise"]),
                "reserved_paise": summary["reserved_paise"], "reserved": paise_to_rupees(summary["reserved_paise"]),
                "available_paise": summary["available_paise"], "available": paise_to_rupees(summary["available_paise"]),
                "approval_threshold": paise_to_rupees(summary["approval_threshold_paise"]),
                "reserve_target": paise_to_rupees(summary["reserve_target_paise"]),
                "safe_to_spend_paise": summary["safe_to_spend_paise"], "safe_to_spend": paise_to_rupees(summary["safe_to_spend_paise"]),
                "current_reserve_shortage_paise": summary["current_reserve_shortage_paise"],
                "current_reserve_shortage": paise_to_rupees(summary["current_reserve_shortage_paise"]),
                "reserve_protection_mode": summary["reserve_protection_mode"],
            }
        }


@app.get("/api/budget/preview")
def preview_cashflow_impact(amount_paise: Annotated[int, Query(ge=0)], invoice_id: int | None = None):
    """Backend-authoritative predictive cash-flow impact preview (English, Hindi, Marathi)."""
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        budget = database.compute_budget_summary(con, shop_id)
        own_reserved = 0
        if invoice_id is not None:
            own_reserved = int(
                con.execute(
                    "SELECT COALESCE(SUM(requested_amount_paise), 0) AS total FROM approvals WHERE invoice_id = ? AND status = 'pending'",
                    (invoice_id,),
                ).fetchone()["total"]
            )
        proj = database.compute_cashflow_projection(budget, amount_paise, exclude_reserved_paise=own_reserved)
        return {"projection": proj}


@app.put("/api/budget")
def update_budget(payload: BudgetUpdate):
    ensure_db()
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        summary = database.compute_budget_summary(con, shop_id)
        committed_paise = summary["paid_paise"] + summary["reserved_paise"]
        require(
            payload.limit_paise >= committed_paise,
            f"Weekly budget cannot be lower than committed spending ({_format_inr(committed_paise)}).",
            400,
        )
        current = database.get_active_budget(con, shop_id)
        p_start = payload.period_start or current["period_start"]
        p_end = payload.period_end or current["period_end"]
        require(p_end >= p_start, "Budget period end must be on or after start date.", 400)
        new_threshold = payload.approval_threshold_paise if payload.approval_threshold_paise is not None else int(current["approval_threshold_paise"])
        new_reserve = payload.reserve_target_paise if payload.reserve_target_paise is not None else int(current["reserve_target_paise"])
        cur_mode = current["reserve_protection_mode"] if "reserve_protection_mode" in current.keys() else "ADVISORY"
        new_mode = payload.reserve_protection_mode or cur_mode
        con.execute(
            """
            UPDATE budgets
            SET limit_paise = ?, approval_threshold_paise = ?, reserve_target_paise = ?,
                reserve_protection_mode = ?, period_start = ?, period_end = ?, updated_at = ?
            WHERE id = ?
            """,
            (payload.limit_paise, new_threshold, new_reserve, new_mode, p_start, p_end, now, int(current["id"])),
        )
        con.execute(
            "UPDATE shops SET approval_threshold_paise = ?, rent_reserve_paise = ?, reserve_protection_mode = ?, updated_at = ? WHERE id = ?",
            (new_threshold, new_reserve, new_mode, now, shop_id),
        )
        database.log_audit(
            con, shop_id, actor_user_id=owner_id, event_type="budget_updated", decision="Updated",
            reason=f"Weekly budget set to {_format_inr(payload.limit_paise)}, approval threshold {_format_inr(new_threshold)}, reserve target {_format_inr(new_reserve)}, mode {new_mode}.",
            amount_paise=payload.limit_paise, is_demo=int(current["is_demo"]), created_at=now,
        )
        _rotate_version(con, shop_id)
        budget = dict(database.get_active_budget(con, shop_id))
        updated_summary = database.compute_budget_summary(con, shop_id)
        return {"budget": {**budget, "limit": paise_to_rupees(updated_summary["limit_paise"]), **updated_summary}}


# ---------------------------------------------------------------------------
# Approvals CRUD (strictly enforces safety checks)
# ---------------------------------------------------------------------------

@app.get("/api/approvals")
def list_approvals(status: str | None = None, include_demo: bool = True):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        where = ["a.shop_id = ?"]
        params: list[Any] = [shop_id]
        if not include_demo:
            where.append("a.is_demo = 0")
        if status:
            where.append("a.status = ?")
            params.append(status)
        rows = con.execute(
            f"""
            SELECT a.*, i.invoice_number, i.supplier_name_raw, i.po_number_raw,
                   i.status AS invoice_status, i.three_way_status
            FROM approvals a JOIN invoices i ON i.id = a.invoice_id
            WHERE {' AND '.join(where)}
            ORDER BY CASE WHEN a.status = 'pending' THEN 0 ELSE 1 END, a.id DESC
            """,
            params,
        ).fetchall()
        return {"approvals": [{**dict(r), "requested_amount": paise_to_rupees(int(r["requested_amount_paise"]))} for r in rows]}


@app.get("/api/approvals/{approval_id}")
def get_approval(approval_id: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        row = con.execute(
            """
            SELECT a.*, i.invoice_number, i.supplier_name_raw, i.po_number_raw, i.status AS invoice_status
            FROM approvals a JOIN invoices i ON i.id = a.invoice_id
            WHERE a.id = ? AND a.shop_id = ?
            """,
            (approval_id, shop_id),
        ).fetchone()
        require(row is not None, "Approval request not found.", 404)
        return {"approval": {**dict(row), "requested_amount": paise_to_rupees(int(row["requested_amount_paise"]))}}


@app.post("/api/approvals", status_code=201)
def create_approval(payload: ApprovalCreate):
    ensure_db()
    now = utc_now()
    try:
        with database.transaction(db) as con:
            owner_id, shop_id = database.get_default_context(con)
            inv = con.execute("SELECT * FROM invoices WHERE id = ? AND shop_id = ?", (payload.invoice_id, shop_id)).fetchone()
            require(inv is not None, "Invoice not found.", 404)
            require(inv["status"] == "Review", "Approval requests can only be created for invoices in Review.", 409)
            require(inv["action"] == "approve", "Safety checks are unresolved; approval request cannot bypass holds.", 409)
            cur = con.execute(
                """
                INSERT INTO approvals
                    (shop_id, invoice_id, requested_amount_paise, status, reason, requested_at, is_demo, created_at, updated_at)
                VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                """,
                (shop_id, payload.invoice_id, int(inv["amount_paise"]), payload.reason, now, 1 if payload.is_demo else int(inv["is_demo"]), now, now),
            )
            database.log_audit(
                con, shop_id, invoice_id=payload.invoice_id, purchase_order_id=inv["purchase_order_id"],
                actor_user_id=owner_id, event_type="approval_requested", decision="Pending",
                reason=payload.reason, invoice_number=inv["invoice_number"], amount_paise=int(inv["amount_paise"]),
                is_demo=1 if payload.is_demo else int(inv["is_demo"]), created_at=now,
            )
            _rotate_version(con, shop_id)
            row = dict(con.execute("SELECT * FROM approvals WHERE id = ?", (int(cur.lastrowid),)).fetchone())
            return {"approval": row}
    except database.INTEGRITY_ERRORS as exc:
        _handle_integrity(exc, "A pending approval request already exists for this invoice.")


@app.post("/api/approvals/{approval_id}/decide")
def decide_approval(approval_id: int, payload: ApprovalDecision):
    ensure_db()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        app_row = con.execute("SELECT * FROM approvals WHERE id = ? AND shop_id = ?", (approval_id, shop_id)).fetchone()
        require(app_row is not None, "Approval request not found.", 404)
        require(app_row["status"] == "pending", "Approval request is already decided.", 409)
        inv = con.execute("SELECT * FROM invoices WHERE id = ? AND shop_id = ?", (int(app_row["invoice_id"]), shop_id)).fetchone()
        require(inv is not None and inv["status"] == "Review", "Invoice is no longer awaiting review.", 409)
        if payload.decision == "approve":
            require(inv["action"] == "approve", "Mandatory safety checks are unresolved. Cannot approve payment.", 409)
            require(inv["three_way_status"] not in ("held", "incomplete"), "Three-way match is incomplete or held. Cannot bypass.", 409)
            app_keys = app_row.keys()
            app_reason = app_row["approval_reason"] if "approval_reason" in app_keys else "above_threshold"
            if app_reason in ("reserve_protection", "both") and not payload.acknowledge_reserve_override:
                short_paise = int(app_row["reserve_shortage_paise"]) if "reserve_shortage_paise" in app_keys else 0
                raise HTTPException(
                    400,
                    f"Explicit owner acknowledgement of the {_format_inr(short_paise)} rent reserve shortage is required before approving this payment.",
                )
            if payload.acknowledge_reserve_override:
                con.execute(
                    "UPDATE approvals SET reserve_override_acknowledged = 1, updated_at = ? WHERE id = ?",
                    (utc_now(), approval_id),
                )
                database.log_audit(
                    con, shop_id, invoice_id=int(inv["id"]), purchase_order_id=inv["purchase_order_id"],
                    actor_user_id=owner_id, event_type="reserve_override_acknowledged", day_label=inv["day_label"],
                    invoice_number=inv["invoice_number"], amount_paise=int(inv["amount_paise"]),
                    decision="Acknowledged",
                    reason=f"Owner explicitly acknowledged rent reserve shortage before approving {inv['invoice_number']}.",
                    is_demo=int(inv["is_demo"]), created_at=utc_now(),
                )
            if payload.note:
                con.execute("UPDATE approvals SET decision_note = ? WHERE id = ?", (payload.note.strip(), approval_id))
            invoice_result = _decide_invoice(con, shop_id, owner_id, int(inv["id"]), approved=True)
        else:
            invoice_result = _reject_invoice(con, shop_id, owner_id, int(inv["id"]), note=payload.note)
        _rotate_version(con, shop_id)
        pending_pid = invoice_result.pop("_pending_dispatch_payment_id", None)
        pending_prov = invoice_result.pop("_pending_dispatch_provider", None)
        inv_id_final = int(inv["id"])
        updated_approval = dict(con.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone())
    if pending_pid is not None:
        _dispatch_reserved_payout(pending_pid, pending_prov, actor_user_id=owner_id)
        with database.connection(db) as con:
            invoice_result = _serialize_invoice_row(con.execute("SELECT * FROM invoices WHERE id = ?", (inv_id_final,)).fetchone())
    return {"approval": updated_approval, "invoice": invoice_result}


# ---------------------------------------------------------------------------
# Audit Logs Read API
# ---------------------------------------------------------------------------

@app.get("/api/audit-logs")
def list_audit_logs(
    event_type: str | None = None,
    decision: str | None = None,
    invoice_number: str | None = None,
    include_demo: bool = True,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        where = ["shop_id = ?"]
        params: list[Any] = [shop_id]
        if not include_demo:
            where.append("is_demo = 0")
        if event_type:
            where.append("event_type = ?")
            params.append(event_type)
        if decision:
            where.append("decision = ?")
            params.append(decision)
        if invoice_number:
            where.append("invoice_number = ?")
            params.append(norm(invoice_number))
        params.append(limit)
        rows = con.execute(
            f"SELECT * FROM audit_logs WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
        return {
            "audit_logs": [
                {**dict(r), "amount": paise_to_rupees(int(r["amount_paise"])), "metadata": json.loads(r["metadata_json"] or "{}")}
                for r in rows
            ]
        }


@app.get("/api/audit-logs/{log_id}")
def get_audit_log(log_id: int):
    ensure_db()
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        row = con.execute("SELECT * FROM audit_logs WHERE id = ? AND shop_id = ?", (log_id, shop_id)).fetchone()
        require(row is not None, "Audit log entry not found.", 404)
        return {
            "audit_log": {
                **dict(row),
                "amount": paise_to_rupees(int(row["amount_paise"])),
                "metadata": json.loads(row["metadata_json"] or "{}"),
            }
        }


# =============================================================================
# RP-1 Isolated Evaluation Dashboard APIs
# =============================================================================

class EvaluationRunRequest(BaseModel):
    dataset_id: Literal["rp1_extended", "original_week", "combined"] = "rp1_extended"


class ManualSessionRequest(BaseModel):
    dataset_id: Literal["rp1_extended", "original_week", "combined"] = "rp1_extended"
    reviewer_name: str = Field(default="Human Reviewer", min_length=1, max_length=100)
    answers: dict[str, Literal["Pay", "Block", "Hold", "Approve"]]
    started_at: str
    completed_at: str | None = None
    duration_seconds: int = Field(default=0, ge=0, le=86400)


class InvoiceAnnotationRequest(BaseModel):
    invoice_id: int
    expected_decision: Literal["Pay", "Block", "Hold", "Approve"]
    notes: str | None = Field(default=None, max_length=500)


@app.get("/api/evaluation/overview")
def evaluation_overview(dataset_id: str = Query(default="rp1_extended")):
    ensure_db()
    if dataset_id not in ("rp1_extended", "original_week", "combined"):
        raise HTTPException(400, "Invalid dataset_id.")
    with database.connection(db) as con:
        _, shop_id = database.get_default_context(con)
        op_budget = database.compute_budget_summary(con, shop_id)
        run_row = con.execute(
            "SELECT * FROM evaluation_runs WHERE shop_id = ? AND dataset_id = ? ORDER BY id DESC LIMIT 1",
            (shop_id, dataset_id),
        ).fetchone()
        manual_row = con.execute(
            "SELECT * FROM evaluation_manual_sessions WHERE shop_id = ? AND dataset_id = ? ORDER BY id DESC LIMIT 1",
            (shop_id, dataset_id),
        ).fetchone()
        op_invoices = con.execute(
            """
            SELECT i.id, i.invoice_number, i.supplier_name_raw, i.po_number_raw,
                   i.amount_paise, i.status, i.final_decision_label, i.reason, i.created_at,
                   a.expected_decision AS annotated_expected, a.notes AS annotation_notes
            FROM invoices i
            LEFT JOIN invoice_annotations a ON a.invoice_id = i.id
            WHERE i.shop_id = ? AND i.is_demo = 0
            ORDER BY i.id DESC LIMIT 20
            """,
            (shop_id,),
        ).fetchall()

    latest_run = None
    if run_row:
        latest_run = {
            "id": int(run_row["id"]),
            "dataset_id": run_row["dataset_id"],
            "dataset_version": run_row["dataset_version"],
            "budget_limit_paise": int(run_row["budget_limit_paise"]),
            "approval_threshold_paise": int(run_row["approval_threshold_paise"]),
            "reserve_target_paise": int(run_row["reserve_target_paise"]),
            "provider_used": run_row["provider_used"],
            "metrics": json.loads(run_row["metrics_json"]),
            "scenarios": json.loads(run_row["scenarios_json"]),
            "started_at": run_row["started_at"],
            "completed_at": run_row["completed_at"],
        }
    latest_manual = None
    if manual_row:
        latest_manual = {
            "id": int(manual_row["id"]),
            "dataset_id": manual_row["dataset_id"],
            "reviewer_name": manual_row["reviewer_name"],
            "metrics": json.loads(manual_row["metrics_json"]),
            "scenarios": json.loads(manual_row["scenarios_json"]),
            "started_at": manual_row["started_at"],
            "completed_at": manual_row["completed_at"],
            "duration_seconds": int(manual_row["duration_seconds"]),
        }

    return {
        "dataset_id": dataset_id,
        "dataset_version": evaluation_engine.DATASET_VERSION,
        "available_datasets": [
            {"id": "rp1_extended", "label": "RP-1 Extended Benchmark (16 cases)"},
            {"id": "original_week", "label": "Original Sample Week (8 cases)"},
            {"id": "combined", "label": "Combined Benchmark (24 cases)"},
        ],
        "frozen_rules": {
            "budget_limit_inr": evaluation_engine.FROZEN_BUDGET_LIMIT_PAISE // 100,
            "approval_threshold_inr": evaluation_engine.FROZEN_APPROVAL_THRESHOLD_PAISE // 100,
            "reserve_target_inr": evaluation_engine.FROZEN_RESERVE_TARGET_PAISE // 100,
            "operational_budget_limit_inr": op_budget["limit_paise"] // 100,
            "audit_note": (
                "The original 8-bill sample week was designed for a ₹20,000 limit "
                "(bill-8 hits ₹21,000 > ₹20,000 and must Block). Both AI and manual "
                "benchmark runs freeze ₹20,000 / ₹5,500 threshold independently of the "
                "operational shop budget."
            ),
        },
        "latest_run": latest_run,
        "latest_manual": latest_manual,
        "operational_tests": [dict(r) for r in op_invoices],
    }


@app.post("/api/evaluation/run")
def run_evaluation_endpoint(payload: EvaluationRunRequest):
    """Execute benchmark in an isolated temporary DB (never touches operational tables or RazorpayX)."""
    ensure_db()
    run_data = evaluation_engine.run_isolated_evaluation(payload.dataset_id)
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        cur = con.execute(
            """
            INSERT INTO evaluation_runs (
                shop_id, dataset_id, dataset_version, budget_limit_paise,
                approval_threshold_paise, reserve_target_paise, provider_used,
                metrics_json, scenarios_json, started_at, completed_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                shop_id, run_data["dataset_id"], run_data["dataset_version"],
                run_data["budget_limit_paise"], run_data["approval_threshold_paise"],
                run_data["reserve_target_paise"], run_data["provider_used"],
                json.dumps(run_data["metrics"]), json.dumps(run_data["scenarios"]),
                run_data["started_at"], run_data["completed_at"], now,
            ),
        )
        run_data["id"] = int(cur.lastrowid)
        database.log_audit(
            con, shop_id, actor_user_id=owner_id, event_type="evaluation_run",
            day_label="System", decision=run_data["metrics"]["first_decision_accuracy"]["display"],
            reason=f"Ran isolated RP-1 evaluation '{payload.dataset_id}' ({run_data['metrics']['total_evaluated']} cases, mocked local ledger).",
            is_demo=0, created_at=now,
        )
    return {"run": run_data}


@app.get("/api/evaluation/manual-pack")
def get_manual_review_pack(dataset_id: str = Query(default="rp1_extended")):
    """Return strictly blind reviewer packet (no AI outputs, expected answers, or hints)."""
    if dataset_id not in ("rp1_extended", "original_week", "combined"):
        raise HTTPException(400, "Invalid dataset_id.")
    return evaluation_engine.get_blind_manual_pack(dataset_id)


@app.post("/api/evaluation/manual-sessions", status_code=201)
def submit_manual_session(payload: ManualSessionRequest):
    ensure_db()
    try:
        metrics, scored = evaluation_engine.score_manual_answers(payload.dataset_id, payload.answers)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    completed_at = payload.completed_at or utc_now()
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        cur = con.execute(
            """
            INSERT INTO evaluation_manual_sessions (
                shop_id, dataset_id, dataset_version, reviewer_name,
                answers_json, metrics_json, scenarios_json,
                started_at, completed_at, duration_seconds, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                shop_id, payload.dataset_id, evaluation_engine.DATASET_VERSION,
                payload.reviewer_name.strip(), json.dumps(payload.answers),
                json.dumps(metrics), json.dumps(scored),
                payload.started_at, completed_at, int(payload.duration_seconds), now,
            ),
        )
        sid = int(cur.lastrowid)
        database.log_audit(
            con, shop_id, actor_user_id=owner_id, event_type="evaluation_manual_baseline",
            day_label="System", decision=metrics["first_decision_accuracy"]["display"],
            reason=f"Completed blind manual baseline '{payload.dataset_id}' by {payload.reviewer_name.strip()} in {payload.duration_seconds}s.",
            is_demo=0, created_at=now,
        )
    return {
        "session": {
            "id": sid,
            "dataset_id": payload.dataset_id,
            "reviewer_name": payload.reviewer_name.strip(),
            "metrics": metrics,
            "scenarios": scored,
            "started_at": payload.started_at,
            "completed_at": completed_at,
            "duration_seconds": int(payload.duration_seconds),
        }
    }


@app.post("/api/evaluation/annotations")
def save_invoice_annotation(payload: InvoiceAnnotationRequest):
    ensure_db()
    now = utc_now()
    with database.transaction(db) as con:
        owner_id, shop_id = database.get_default_context(con)
        inv = con.execute("SELECT id, invoice_number FROM invoices WHERE id = ? AND shop_id = ?", (payload.invoice_id, shop_id)).fetchone()
        require(inv is not None, "Invoice not found.", 404)
        con.execute(
            """
            INSERT INTO invoice_annotations (shop_id, invoice_id, expected_decision, notes, annotated_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(invoice_id) DO UPDATE SET
                expected_decision = excluded.expected_decision,
                notes = excluded.notes,
                annotated_by = excluded.annotated_by,
                updated_at = excluded.updated_at
            """,
            (shop_id, payload.invoice_id, payload.expected_decision, payload.notes, owner_id, now, now),
        )
    return {"ok": True, "invoice_id": payload.invoice_id, "expected_decision": payload.expected_decision}


@app.get("/api/evaluation/report.csv")
def export_evaluation_csv(dataset_id: str = Query(default="rp1_extended")):
    ov = evaluation_overview(dataset_id)
    run_data = ov["latest_run"]
    require(run_data is not None, "Run an evaluation first before exporting a report.", 404)
    csv_bytes = evaluation_engine.generate_evaluation_csv(run_data, ov["latest_manual"])
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="VyapaarRakshak_Evaluation_{dataset_id}.csv"'},
    )


@app.get("/api/evaluation/report.pdf")
def export_evaluation_pdf(dataset_id: str = Query(default="rp1_extended")):
    ov = evaluation_overview(dataset_id)
    run_data = ov["latest_run"]
    require(run_data is not None, "Run an evaluation first before exporting a report.", 404)
    pdf_bytes = evaluation_engine.generate_evaluation_pdf(run_data, ov["latest_manual"])
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="VyapaarRakshak_Evaluation_{dataset_id}.pdf"',
            "X-Content-Type-Options": "nosniff",
        },
    )


if __name__ == "__main__":
    import threading
    import webbrowser
    import uvicorn

    ensure_db()
    threading.Timer(2, lambda: webbrowser.open("http://127.0.0.1:8765")).start()
    uvicorn.run(app, host="127.0.0.1", port=8765)
